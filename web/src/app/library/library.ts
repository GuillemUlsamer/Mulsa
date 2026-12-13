import { Component, computed, effect, inject, OnDestroy, OnInit, signal, untracked } from '@angular/core';
import { AlbumInfo, AliasSyncStatus, Api, ArtistAlias, ArtistInfo, ArtistRecommendation, LibraryTrack } from '../api';
import { Page } from '../page/page';

type SortKey = 'name' | 'duration' | 'album' | 'year' | 'genre';
type FilterType = 'artist' | 'album' | 'genre' | 'series';

@Component({
  imports: [Page],
  selector: 'app-library',
  styleUrl: './library.scss',
  templateUrl: './library.html',
})
export class Library implements OnInit, OnDestroy {
  api = inject(Api);

  tracks = signal<LibraryTrack[]>([]);
  loading = signal(true);
  query = signal('');

  activeFilter = signal<{ type: FilterType; value: string; artistId?: number } | null>(null);
  artistIdentities = signal<Record<string, string[]>>({});
  unifyAliases = signal(true);
  aliasSync = signal<AliasSyncStatus | null>(null);
  private syncTimer: ReturnType<typeof setInterval> | null = null;

  // Estado de la ficha de álbum
  albumData = signal<AlbumInfo | null>(null);
  albumLoading = signal(false);
  albumFlipped = signal(false);
  coverFailed = signal(false);
  backFailed = signal(false);
  private albumCache = new Map<string, AlbumInfo>();

  // Estado de la ficha de artista
  artistData = signal<ArtistInfo | null>(null);
  artistLoading = signal(false);
  artistPhotoFailed = signal(false);
  artistRec = signal<ArtistRecommendation | null>(null);
  artistRecLoading = signal(false);
  artistRecEmpty = signal(false);
  private artistCache = new Map<string, ArtistInfo>();
  private seenRecIds = new Map<string, number[]>();

  sortBy = signal<SortKey>('name');
  sortDir = signal<1 | -1>(1);
  selectedPath = signal<string | null>(null);
  playingPath = signal<string | null>(null);

  isAlbumView = computed(() => this.activeFilter()?.type === 'album');

  localArtistsLower = computed(() => {
    const set = new Set<string>();
    for (const t of this.tracks()) {
      if (t.artist) set.add(t.artist.trim().toLowerCase());
    }
    return set;
  });

  // Conjunto de nombres en minusculas pertenecientes al artista activo (incluyendo aliases si esta unificado)
  activeArtistNameSet = computed(() => {
    const f = this.activeFilter();
    if (f?.type !== 'artist') return new Set<string>();
    const base = f.value.trim().toLowerCase();
    const set = new Set<string>([base]);
    if (!this.unifyAliases()) return set;

    const fromData = this.artistData()?.unified_names || [];
    for (const n of fromData) set.add(n.trim().toLowerCase());

    const fromMap = this.artistIdentities()[base] || [];
    for (const n of fromMap) set.add(n.trim().toLowerCase());
    return set;
  });

  constructor() {
    effect(() => {
      const f = this.activeFilter();
      untracked(() => {
        if (f?.type === 'album') {
          this.loadAlbum(f.value);
          this.artistData.set(null);
          this.artistRec.set(null);
          this.artistRecEmpty.set(false);
        } else if (f?.type === 'artist') {
          this.loadArtist(f.value, f.artistId);
          this.albumData.set(null);
          this.albumFlipped.set(false);
        } else {
          this.albumData.set(null);
          this.albumFlipped.set(false);
          this.artistData.set(null);
          this.artistRec.set(null);
          this.artistRecEmpty.set(false);
        }
      });
    });
  }

  filtered = computed(() => {
    const q = this.query().trim().toLowerCase();
    const filter = this.activeFilter();
    const key = this.sortBy();
    const dir = this.sortDir();

    let list = this.tracks();

    if (filter) {
      if (filter.type === 'series') {
        const sLow = filter.value.toLowerCase();
        list = list.filter(t => {
          const alb = (t.album || '').toLowerCase();
          return alb === sLow || alb.startsWith(sLow + ' ') || alb.startsWith(sLow + ' -') || alb.startsWith(sLow + ':');
        });
      } else if (filter.type === 'artist') {
        const nameSet = this.activeArtistNameSet();
        list = list.filter(t => nameSet.has((t.artist || '').trim().toLowerCase()));
      } else {
        const field = filter.type;
        list = list.filter(t => t[field] === filter.value);
      }
    }
    if (q) {
      list = list.filter(t =>
        t.artist.toLowerCase().includes(q) ||
        t.title.toLowerCase().includes(q)
      );
    }

    return [...list].sort((a, b) => {
      if (key === 'duration') {
        return (a.duration - b.duration) * dir;
      }
      if (key === 'name') {
        const nameA = a.artist ? `${a.artist} - ${a.title}` : a.title;
        const nameB = b.artist ? `${b.artist} - ${b.title}` : b.title;
        return nameA.localeCompare(nameB, undefined, { sensitivity: 'base', numeric: true }) * dir;
      }
      return a[key].localeCompare(b[key], undefined, { sensitivity: 'base', numeric: true }) * dir;
    });
  });

  albumTracks = computed(() => {
    const f = this.activeFilter();
    if (f?.type !== 'album') return [];
    return this.tracks().filter(t => t.album === f.value);
  });

  artistTracks = computed(() => {
    const f = this.activeFilter();
    if (f?.type !== 'artist') return [];
    const nameSet = this.activeArtistNameSet();
    return this.tracks().filter(t => nameSet.has((t.artist || '').trim().toLowerCase()));
  });

  totalDuration = computed(() => {
    const total = this.filtered().reduce((acc, t) => acc + (t.duration || 0), 0);
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h > 0) {
      return `${h}:${m < 10 ? '0' : ''}${m}:${s < 10 ? '0' : ''}${s}`;
    }
    return `${m}:${s < 10 ? '0' : ''}${s}`;
  });

  hasFilters = computed(() => Boolean(this.activeFilter() || this.query().trim()));

  ngOnInit() {
    this.load();
    this.api.artistIdentitiesSyncStatus().subscribe({
      next: st => {
        this.artistIdentities.set(st.identities || {});
        this.aliasSync.set(st);
        if (st.running) this.startSyncPolling();
      },
    });
  }

  ngOnDestroy() {
    this.stopSyncPolling();
  }

  startSyncAllAliases() {
    if (this.aliasSync()?.running) return;
    this.api.syncArtistIdentities().subscribe({
      next: st => {
        this.aliasSync.set(st);
        this.artistIdentities.set(st.identities || {});
        if (st.running) this.startSyncPolling();
      },
    });
  }

  private startSyncPolling() {
    if (this.syncTimer) return;
    this.syncTimer = setInterval(() => {
      this.api.artistIdentitiesSyncStatus().subscribe({
        next: st => {
          this.aliasSync.set(st);
          this.artistIdentities.set(st.identities || {});
          if (!st.running) {
            this.stopSyncPolling();
          }
        },
      });
    }, 1500);
  }

  private stopSyncPolling() {
    if (this.syncTimer) {
      clearInterval(this.syncTimer);
      this.syncTimer = null;
    }
  }

  load() {
    this.loading.set(true);
    this.api.library().subscribe({
      next: list => {
        this.tracks.set(list);
        this.loading.set(false);
      },
      error: () => this.loading.set(false),
    });
  }

  private loadAlbum(albumName: string) {
    this.albumFlipped.set(false);
    this.coverFailed.set(false);
    this.backFailed.set(false);

    const cached = this.albumCache.get(albumName);
    if (cached) {
      this.albumData.set(cached);
      this.albumLoading.set(false);
      return;
    }

    const local = this.tracks().filter(t => t.album === albumName);
    const distinctArtists = [...new Set(local.map(t => t.artist).filter(Boolean))];
    const artistHint = distinctArtists.length === 1 ? distinctArtists[0] : 'Various';

    this.albumData.set(null);
    this.albumLoading.set(true);
    this.api.albumInfo(albumName, artistHint).subscribe({
      next: info => {
        this.albumCache.set(albumName, info);
        if (this.activeFilter()?.type === 'album' && this.activeFilter()?.value === albumName) {
          this.albumData.set(info);
        }
        this.albumLoading.set(false);
      },
      error: () => {
        this.albumLoading.set(false);
      },
    });
  }

  private loadArtist(artistName: string, artistId?: number) {
    this.artistPhotoFailed.set(false);
    this.artistRec.set(null);
    this.artistRecEmpty.set(false);

    const cacheKey = artistId ? `id:${artistId}` : `name:${artistName.toLowerCase()}`;
    const cached = this.artistCache.get(cacheKey);
    if (cached) {
      this.artistData.set(cached);
      this.artistLoading.set(false);
      return;
    }

    this.artistData.set(null);
    this.artistLoading.set(true);
    this.api.artistInfo(artistName, artistId).subscribe({
      next: info => {
        this.artistCache.set(cacheKey, info);
        if (info.id) this.artistCache.set(`id:${info.id}`, info);
        if (info.unified_names?.length) {
          const cur = { ...this.artistIdentities() };
          for (const n of info.unified_names) {
            cur[n.trim().toLowerCase()] = info.unified_names;
          }
          this.artistIdentities.set(cur);
        }
        if (this.activeFilter()?.type === 'artist' && this.activeFilter()?.value === artistName) {
          this.artistData.set(info);
        }
        this.artistLoading.set(false);
      },
      error: () => {
        this.artistLoading.set(false);
      },
    });
  }

  selectAlias(alias: ArtistAlias, event: Event) {
    event.stopPropagation();
    if (!alias?.name) return;
    this.activeFilter.set({ type: 'artist', value: alias.name, artistId: alias.id });
  }

  hasLocalArtist(name: string): boolean {
    return this.localArtistsLower().has(name.trim().toLowerCase());
  }

  discoverArtistMusic(artistName: string) {
    if (this.artistRecLoading()) return;
    const seen = this.seenRecIds.get(artistName) || [];
    const artistId = this.artistData()?.id;

    this.artistRecLoading.set(true);
    this.artistRecEmpty.set(false);
    this.api.artistRecommend(artistName, artistId, seen).subscribe({
      next: rec => {
        if (this.activeFilter()?.type === 'artist' && this.activeFilter()?.value === artistName) {
          if (rec.found) {
            this.artistRec.set(rec);
            if (rec.id) {
              this.seenRecIds.set(artistName, [...seen, rec.id]);
            }
          } else {
            this.artistRecEmpty.set(true);
          }
        }
        this.artistRecLoading.set(false);
      },
      error: () => {
        this.artistRecLoading.set(false);
      },
    });
  }

  artistInitials(name: string): string {
    return name
      .split(/\s+/)
      .filter(Boolean)
      .slice(0, 2)
      .map(p => p[0].toUpperCase())
      .join('');
  }

  sort(key: SortKey) {
    if (this.sortBy() === key) {
      this.sortDir.set(this.sortDir() === 1 ? -1 : 1);
    } else {
      this.sortBy.set(key);
      this.sortDir.set(1);
    }
  }

  toggleFilter(type: FilterType, value: string, event: Event) {
    event.stopPropagation();
    if (!value) return;
    const cur = this.activeFilter();
    if (cur && cur.type === type && cur.value.toLowerCase() === value.toLowerCase()) {
      this.activeFilter.set(null);
    } else {
      this.activeFilter.set({ type, value });
    }
  }

  clearAllFilters() {
    this.activeFilter.set(null);
    this.query.set('');
  }

  play(track: LibraryTrack) {
    this.selectedPath.set(track.path);
    this.playingPath.set(track.path);
    this.api.playTrack(track.path).subscribe();
  }

  formatDuration(sec: number): string {
    if (!sec || sec <= 0) return '0:00';
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return `${m}:${s < 10 ? '0' : ''}${s}`;
  }

  highlightParts(text: string): { text: string; match: boolean }[] {
    const q = this.query().trim();
    if (!q || !text) return [{ text, match: false }];

    const escaped = q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const parts = text.split(new RegExp(`(${escaped})`, 'gi'));

    return parts
      .filter(part => part.length > 0)
      .map(part => ({
        text: part,
        match: part.toLowerCase() === q.toLowerCase(),
      }));
  }
}
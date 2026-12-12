import { Component, computed, inject, OnInit, signal } from '@angular/core';
import { Api, LibraryTrack } from '../api';
import { Page } from '../page/page';

type SortKey = 'name' | 'duration' | 'album' | 'year' | 'genre';
type FilterType = 'artist' | 'album' | 'genre';

@Component({
  imports: [Page],
  selector: 'app-library',
  styleUrl: './library.scss',
  templateUrl: './library.html',
})
export class Library implements OnInit {
  api = inject(Api);

  tracks = signal<LibraryTrack[]>([]);
  loading = signal(true);
  query = signal('');

  activeFilter = signal<{ type: FilterType; value: string } | null>(null);

  sortBy = signal<SortKey>('name');
  sortDir = signal<1 | -1>(1);
  selectedPath = signal<string | null>(null);
  playingPath = signal<string | null>(null);

  filtered = computed(() => {
    const q = this.query().trim().toLowerCase();
    const filter = this.activeFilter();
    const key = this.sortBy();
    const dir = this.sortDir();

    let list = this.tracks();

    if (filter) {
      list = list.filter(t => t[filter.type] === filter.value);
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
    if (cur && cur.type === type && cur.value === value) {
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
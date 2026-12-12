import { Component, computed, inject, OnInit, signal } from '@angular/core';
import { Api, LibraryTrack } from '../api';
import { Page } from '../page/page';

type SortKey = 'title' | 'artist' | 'album' | 'year' | 'genre' | 'duration';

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

  filterArtist = signal<string | null>(null);
  filterAlbum = signal<string | null>(null);
  filterGenre = signal<string | null>(null);

  sortBy = signal<SortKey>('title');
  sortDir = signal<1 | -1>(1);
  selectedPath = signal<string | null>(null);
  playingPath = signal<string | null>(null);

  filtered = computed(() => {
    const q = this.query().trim().toLowerCase();
    const fArtist = this.filterArtist();
    const fAlbum = this.filterAlbum();
    const fGenre = this.filterGenre();
    const key = this.sortBy();
    const dir = this.sortDir();

    let list = this.tracks();

    if (fArtist) {
      list = list.filter(t => t.artist === fArtist);
    }
    if (fAlbum) {
      list = list.filter(t => t.album === fAlbum);
    }
    if (fGenre) {
      list = list.filter(t => t.genre === fGenre);
    }
    if (q) {
      list = list.filter(t =>
        t.title.toLowerCase().includes(q) ||
        t.artist.toLowerCase().includes(q) ||
        t.album.toLowerCase().includes(q) ||
        t.year.toLowerCase().includes(q) ||
        t.genre.toLowerCase().includes(q)
      );
    }

    return [...list].sort((a, b) => {
      if (key === 'duration') {
        return (a.duration - b.duration) * dir;
      }
      return a[key].localeCompare(b[key], undefined, { sensitivity: 'base' }) * dir;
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

  hasFilters = computed(() =>
    Boolean(this.filterArtist() || this.filterAlbum() || this.filterGenre() || this.query().trim())
  );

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

  toggleArtist(artist: string, event: Event) {
    event.stopPropagation();
    if (!artist) return;
    this.filterArtist.set(this.filterArtist() === artist ? null : artist);
  }

  toggleAlbum(album: string, event: Event) {
    event.stopPropagation();
    if (!album) return;
    this.filterAlbum.set(this.filterAlbum() === album ? null : album);
  }

  toggleGenre(genre: string, event: Event) {
    event.stopPropagation();
    if (!genre) return;
    this.filterGenre.set(this.filterGenre() === genre ? null : genre);
  }

  clearAllFilters() {
    this.filterArtist.set(null);
    this.filterAlbum.set(null);
    this.filterGenre.set(null);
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
}
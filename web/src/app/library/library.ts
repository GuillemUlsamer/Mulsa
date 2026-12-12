import { Component, computed, inject, OnInit, signal } from '@angular/core';
import { Api, LibraryTrack } from '../api';
import { Page } from '../page/page';

type SortKey = 'artist' | 'title' | 'duration' | 'album' | 'year' | 'genre';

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
  sortBy = signal<SortKey>('artist');
  sortDir = signal<1 | -1>(1);
  playingPath = signal<string | null>(null);

  filtered = computed(() => {
    const q = this.query().trim().toLowerCase();
    const key = this.sortBy();
    const dir = this.sortDir();

    let list = this.tracks();
    if (q) {
      list = list.filter(t =>
        t.artist.toLowerCase().includes(q) ||
        t.title.toLowerCase().includes(q) ||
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

  play(track: LibraryTrack) {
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
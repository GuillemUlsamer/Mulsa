import { Component, effect, input, signal, untracked } from '@angular/core';

export interface CdTrack {
  artist?: string;
  title: string;
}

@Component({
  selector: 'app-cd-case',
  styleUrl: './cd-case.scss',
  templateUrl: './cd-case.html',
})
export class CdCase {
  title = input.required<string>();
  coverUrl = input<string | null>(null);
  backCoverUrl = input<string | null>(null);
  loading = input(false);
  tracks = input<CdTrack[]>([]);
  size = input('154px');

  flipped = signal(false);
  coverFailed = signal(false);
  backFailed = signal(false);

  constructor() {
    effect(() => {
      this.title();
      this.coverUrl();
      this.backCoverUrl();
      untracked(() => {
        this.flipped.set(false);
        this.coverFailed.set(false);
        this.backFailed.set(false);
      });
    });
  }

  toggleFlip() {
    this.flipped.set(!this.flipped());
  }
}
import { Component, OnInit, OnDestroy, computed, inject, input, signal } from '@angular/core';
import { Router } from '@angular/router';
import { FormsModule } from '@angular/forms';
import { Subscription } from 'rxjs';
import { Api, PlaylistInfo, DiscogsSearchResult } from '../api';
import { Page } from '../page/page';

interface ImportRow {
  vol: string;
  what: string;
  result: string;
  ok: boolean | null;
}

@Component({
  imports: [FormsModule, Page],
  selector: 'app-setup',
  styleUrl: './setup.scss',
  templateUrl: './setup.html',
})
export class Setup implements OnInit, OnDestroy {
  api = inject(Api);
  private router = inject(Router);
  private sub?: Subscription;

  // sin name: pantalla de crear; con name: setup de una playlist de Google existente
  name = input<string>();
  newName = '';
  listId = '';
  volumeCount = 1;
  searchQuery = '';
  searching = signal(false);
  searchError = signal('');
  activeSeries = signal('');
  seriesReleaseId = signal<number | null>(null);
  searchPage = signal(1);
  searchPages = signal(1);
  searchResults = signal<DiscogsSearchResult[]>([]);
  selectedReleases = signal<DiscogsSearchResult[]>([]);
  discogsConfirm = signal<DiscogsSearchResult | null>(null);
  releaseIds: Record<string, string> = {};
  info = signal<PlaylistInfo | null>(null);
  volumes = computed(() => this.info()?.volumes ?? []);
  totalTracks = computed(() => this.volumes().reduce((n, v) => n + v.tracks.length, 0));
  sheetUrl = signal('');
  driveFolder = signal('');
  status = signal('');
  error = signal(false);
  busy = signal(false);
  listMode = signal(false);
  editingVolume = signal<string | null>(null);
  imports = signal<ImportRow[]>([]);
  progress = signal<{ done: number; total: number; pct: number } | null>(null);
  importDoneBanner = signal(false);
  renaming = signal(false);
  renameDraft = '';
  activityTitle = computed(() => {
    const p = this.progress();
    if (p) return `Importing release ${p.done + 1}/${p.total}`;
    if (this.busy()) return 'Importing…';
    return this.imports().length ? 'Recent imports' : 'No imports yet';
  });

  ngOnInit() {
    if (this.name()) {
      this.loadVolumes();
      const auto = history.state?.autoImport;
      const autoList = history.state?.autoImportList;
      if (auto && Array.isArray(auto) && auto.length > 0) {
        this.startImport(this.api.importReleases(this.name()!, auto), true);
      } else if (autoList) {
        this.startImport(this.api.importList(this.name()!, autoList), true);
      }
    } else {
      this.api.settings().subscribe(s => this.driveFolder.set(s.drive_folder));
    }
  }

  ngOnDestroy() {
    this.sub?.unsubscribe();
  }

  loadVolumes() {
    const name = this.name()!;
    this.api.volumes(name).subscribe({ next: r => this.sheetUrl.set(r.url), error: e => this.fail(e) });
    this.api.info(name).subscribe({ next: i => this.info.set(i), error: e => this.fail(e) });
  }

  private fail(e: any) {
    this.busy.set(false);
    this.error.set(true);
    this.status.set(e?.error?.detail ?? 'Error');
  }

  openInDrive() {
    this.api.openUrl(this.sheetUrl()).subscribe();
  }

  startRename() {
    const curr = this.name();
    if (!curr || this.busy()) return;
    this.renameDraft = curr;
    this.renaming.set(true);
  }

  cancelRename() {
    if (!this.busy()) this.renaming.set(false);
  }

saveRename() {
    const curr = this.name();
    const next = this.renameDraft.trim();
    if (!curr || !next || this.busy()) return;
    if (next === curr) {
      this.renaming.set(false);
      return;
    }
    this.busy.set(true);
    this.error.set(false);
    this.status.set('Renaming playlist...');
    this.api.renamePlaylist(curr, next).subscribe({
      next: res => {
        this.busy.set(false);
        this.renaming.set(false);
        this.status.set('Playlist renamed.');
        const cached = this.api.infoCache.get(curr);
        if (cached) {
          this.api.infoCache.delete(curr);
          this.api.infoCache.set(res.name, cached);
        }
        this.api.playlistsStale.set(true);
        this.router.navigate(['/setup', res.name], { replaceUrl: true });
      },
      error: e => this.fail(e),
    });
  }

  create() {
    const name = this.newName.trim();
    if (!name || this.busy()) return;
    this.busy.set(true);
    this.error.set(false);
    this.status.set('Creating...');
    this.api.newPlaylist(name, 1).subscribe({
      next: () => { this.api.playlistsStale.set(true); this.router.navigate(['/setup', name]); },
      error: e => this.fail(e),
    });
  }

  isSelected(id: number): boolean {
    return this.selectedReleases().some(r => r.id === id);
  }

  searchDiscogs(page = 1) {
    const q = this.searchQuery.trim();
    if (!q || this.searching() || this.busy()) return;
    this.activeSeries.set('');
    this.seriesReleaseId.set(null);
    this.searching.set(true);
    this.searchError.set('');
    this.api.discogsSearch(q, 'release', page).subscribe({
      next: res => {
        this.searching.set(false);
        this.searchPage.set(res.page ?? page);
        this.searchPages.set(res.pages ?? 1);
        this.searchResults.set(res.results ?? []);
        if (!res.results?.length) {
          this.searchError.set('No releases found for this search.');
        }
      },
      error: e => {
        this.searching.set(false);
        this.searchError.set(e?.error?.detail ?? 'Error searching Discogs');
      }
    });
  }

  cleanCompilationTitle(raw: string): string {
    let s = raw.replace(/^(Various|Various Artists)\s*[-–—:]\s*/i, '').trim();
    s = s.replace(/\s*[-–—:]?\s+(?:(?:Vol(?:\.|ume)?|Chapter|Part|Pt\.?|#)\s*)?(?:[0-9]+|[IVXLCDM]+)$/i, '').trim();
    return s || raw;
  }

  addSelectedRelease(r: DiscogsSearchResult) {
    if (this.isSelected(r.id)) return;
    if (r.is_master) {
      this.api.discogsMaster(r.id).subscribe({
        next: res => {
          if (!this.isSelected(res.id)) {
            this.pushSelectedRelease({ ...r, id: res.id, is_master: false });
          }
        },
        error: e => this.searchError.set(e?.error?.detail ?? 'Could not resolve master release'),
      });
      return;
    }
    this.pushSelectedRelease(r);
  }

  private pushSelectedRelease(r: DiscogsSearchResult) {
    if (!this.newName.trim()) {
      this.newName = this.activeSeries() || this.cleanCompilationTitle(r.title);
    }
    this.selectedReleases.update(list => [...list, r]);
  }

  askOpenDiscogs(r: DiscogsSearchResult) {
    this.discogsConfirm.set(r);
  }

  confirmOpenDiscogs() {
    const r = this.discogsConfirm();
    if (!r) return;
    this.discogsConfirm.set(null);
    this.api.openUrl(`https://www.discogs.com/release/${r.id}`).subscribe();
  }

  removeSelectedRelease(index: number) {
    this.selectedReleases.update(list => list.filter((_, i) => i !== index));
  }

  moveRelease(index: number, delta: number) {
    const list = [...this.selectedReleases()];
    const target = index + delta;
    if (target < 0 || target >= list.length) return;
    const temp = list[index];
    list[index] = list[target];
    list[target] = temp;
    this.selectedReleases.set(list);
  }

  findSeries(r: DiscogsSearchResult, page = 1) {
    if (this.searching() || this.busy()) return;
    this.searching.set(true);
    this.searchError.set('');
    this.seriesReleaseId.set(r.id);
    this.api.discogsSeries(r.id, page).subscribe({
      next: res => {
        this.searching.set(false);
        this.activeSeries.set(res.series || this.cleanCompilationTitle(r.title));
        this.searchPage.set(res.page ?? page);
        this.searchPages.set(res.pages ?? 1);
        this.searchResults.set(res.results ?? []);
        if (!res.results?.length) {
          this.searchError.set('No releases found for this series.');
        }
      },
      error: e => {
        this.searching.set(false);
        this.searchError.set(e?.error?.detail ?? 'Error searching Discogs series');
      }
    });
  }

  goToSearchPage(delta: number) {
    const next = this.searchPage() + delta;
    if (next < 1 || next > this.searchPages() || this.searching()) return;
    const sid = this.seriesReleaseId();
    if (sid !== null) {
      this.findSeries({ id: sid } as DiscogsSearchResult, next);
    } else {
      this.searchDiscogs(next);
    }
  }

  clearSeries() {
    this.activeSeries.set('');
    this.seriesReleaseId.set(null);
    if (this.searchQuery.trim()) {
      this.searchDiscogs(1);
    } else {
      this.searchResults.set([]);
      this.searchPage.set(1);
      this.searchPages.set(1);
      this.searchError.set('');
    }
  }

  createWithReleases() {
    const name = this.newName.trim();
    const releases = this.selectedReleases();
    if (!name || releases.length === 0 || this.busy()) return;
    this.busy.set(true);
    this.error.set(false);
    this.status.set('Creating playlist...');
    this.api.newPlaylist(name, releases.length).subscribe({
      next: () => {
        this.api.playlistsStale.set(true);
        this.router.navigate(['/setup', name], { state: { autoImport: releases.map(r => r.id) } });
      },
      error: e => this.fail(e),
    });
  }

  createWithList() {
    const name = this.newName.trim();
    const id = this.listId.trim().match(/(\d+)/)?.[1];
    if (!name || !id || this.busy()) return;
    this.busy.set(true);
    this.error.set(false);
    this.status.set('Creating playlist...');
    this.api.newPlaylist(name, 1).subscribe({
      next: () => {
        this.api.playlistsStale.set(true);
        this.router.navigate(['/setup', name], { state: { autoImportList: id } });
      },
      error: e => this.fail(e),
    });
  }

  addEmptyVolume() {
    if (this.busy()) return;
    this.busy.set(true);
    this.error.set(false);
    this.api.addVolume(this.name()!).subscribe({
      next: () => { this.busy.set(false); this.api.playlistsStale.set(true); this.loadVolumes(); },
      error: e => this.fail(e),
    });
  }

  deleteVol(volume: string) {
    if (this.busy()) return;
    this.busy.set(true);
    this.error.set(false);
    this.api.deleteVolume(this.name()!, volume).subscribe({
      next: () => {
        if (this.editingVolume() === volume) this.editingVolume.set(null);
        this.busy.set(false);
        this.api.playlistsStale.set(true);
        this.loadVolumes();
      },
      error: e => this.fail(e),
    });
  }

  toggleVolumeEdit(volume: string) {
    this.editingVolume.update(v => v === volume ? null : volume);
  }

  setup() {
    if (this.busy()) return;
    this.busy.set(true);
    this.error.set(false);
    this.status.set('Setting up volumes...');
    this.api.setupPlaylist(this.name()!, this.volumeCount).subscribe({
      next: () => { this.busy.set(false); this.status.set('Volumes ready.'); this.loadVolumes(); },
      error: e => this.fail(e),
    });
  }

  private parseRelease(raw: string): { id?: string; error?: string } {
    const s = raw.trim();
    if (!s) return {};
    if (/\/master\//.test(s)) return { error: 'This is a master, not a release' };
    const m = s.match(/(\d+)/);
    return m ? { id: m[1] } : { error: 'Not a Discogs ID' };
  }

  importList() {
    const id = this.listId.trim().match(/(\d+)/)?.[1];
    if (!id || this.busy()) return;
    this.imports.set([]);
    this.startImport(this.api.importList(this.name()!, id));
  }

  importRelease(volume: string) {
    const { id, error } = this.parseRelease(this.releaseIds[volume] ?? '');
    if (error) { this.imports.update(r => [{ vol: volume, what: this.releaseIds[volume], result: error, ok: false }, ...r]); return; }
    if (!id || this.busy()) return;
    this.imports.update(r => [{ vol: volume, what: `Release ${id}`, result: 'Importing…', ok: null }, ...r]);
    this.startImport(this.api.importRelease(this.name()!, volume, id));
  }

  private startImport(request: ReturnType<Api['importList']>, showDoneBanner = false) {
    this.busy.set(true);
    this.error.set(false);
    this.importDoneBanner.set(false);
    this.status.set('Importing...');
    request.subscribe({ error: e => this.fail(e) });
    this.sub?.unsubscribe();
    this.sub = this.api.events().subscribe(e => {
      if (e.kind !== 'line') return;
      const t = e.text;
      let m: RegExpMatchArray | null;
      if ((m = t.match(/^Importing release (\d+)\/(\d+)/))) {
        const done = +m[1] - 1, total = +m[2];
        this.progress.set({ done, total, pct: Math.round((done / total) * 100) });
      } else if ((m = t.match(/^(V \d+): (.*) · (\d+) tracks$/))) {
        const row = { vol: m[1], what: m[2], result: `${m[3]} tracks`, ok: true };
        this.imports.update(r => r[0]?.vol === m![1] && r[0].ok === null ? [row, ...r.slice(1)] : [row, ...r]);
      } else if (t.startsWith('Import finished') || t.startsWith('Import failed')) {
        const ok = t.startsWith('Import finished');
        if (!ok) {
          this.error.set(true);
          this.imports.update(r => r[0]?.ok === null ? [{ ...r[0], result: t.replace('Import failed: ', ''), ok: false }, ...r.slice(1)] : r);
        } else if (showDoneBanner) {
          this.importDoneBanner.set(true);
        }
        this.status.set(t);
        this.progress.set(null);
        this.busy.set(false);
        this.api.playlistsStale.set(true);
        this.loadVolumes();
        this.sub?.unsubscribe();
      }
    });
  }
}
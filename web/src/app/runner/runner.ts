import { Component, OnInit, OnDestroy, ElementRef, afterNextRender, computed, effect, inject, input, signal, viewChild } from '@angular/core';
import { Router } from '@angular/router';
import { Subscription } from 'rxjs';
import { Api, LogEvent, PlaylistInfo, Track } from '../api';
import { Page } from '../page/page';

const EASE = 'cubic-bezier(.2,.7,.2,1)';
const WINDOW = 5;

interface Item {
  id: string | null;
  time: string;
  text: string;
  status: string;
  tag: string | null;
}

type Mark = '' | 'busy' | 'done' | 'verify' | 'failed';
type RunState = 'idle' | 'running' | 'finished';

// Dentro del disco (pantalla 3): a la izquierda el libreto con los temas del volumen elegido,
// a la derecha el disco en su bandeja y, al ejecutar, el log en vivo.
@Component({
  imports: [Page],
  selector: 'app-runner',
  styleUrl: './runner.scss',
  templateUrl: './runner.html',
})
export class Runner implements OnInit, OnDestroy {
  api = inject(Api);
  private router = inject(Router);
  private sub?: Subscription;
  private poll?: ReturnType<typeof setInterval>;
  private pendingEdits = new Map<string, { volume: string; row: number; marked: boolean }>();
  private editTimer?: ReturnType<typeof setTimeout>;
  private syncPoll?: ReturnType<typeof setInterval>;
  private inFlightEdits = 0;

  name = input.required<string>();
  info = signal<PlaylistInfo | null>(null);
  items = signal<Item[]>([]);
  runState = signal<RunState>('idle');
  stoppedByUser = false;
  summary = signal('');
  // estado en vivo por tema: clave "volumen|fila"
  marks = signal(new Map() as Map<string, Mark>);  
  current = signal<{ vol: string; song: string } | null>(null);
  processed = signal(0);
  // null = seguir al volumen que se esta procesando
  picked = signal<string | null>(null);
  windowStart = signal(0);
  format = signal<'mp3' | 'flac'>('mp3');
  quality = signal<'normal' | 'high'>('normal');

  private list = viewChild<ElementRef<HTMLElement>>('list');
  private booklet = viewChild<ElementRef<HTMLElement>>('booklet');
  private tray = viewChild<ElementRef<HTMLElement>>('tray');

  isGoogle = () => this.api.playlistsCache().find(p => p.name === this.name())?.source !== 'xlsx';
  playlist = computed(() => this.api.playlistsCache().find(p => p.name === this.name()));
  volumes = computed(() => this.info()?.volumes ?? []);
  activeVolume = computed(() => {
    const vols = this.volumes();
    const want = this.picked() ?? this.current()?.vol;
    return vols.find(v => v.title === want) ?? vols[0] ?? null;
  });
  activeIndex = computed(() => this.volumes().findIndex(v => v === this.activeVolume()));
  // ventana de 5 volumenes centrada en el activo; "..." a los lados para desplazarla
  visibleVolumes = computed(() => this.volumes().slice(this.windowStart(), this.windowStart() + WINDOW));
  pending = computed(() => { const i = this.info(); return i ? i.marked - i.downloaded : 0; });
  review = computed(() => {
    const out: { kind: Mark; ref: string; text: string }[] = [];
    for (const v of this.volumes()) {
      for (const t of v.tracks) {
        const m = this.mark(v.title, t);
        if (m === 'verify' || m === 'failed') out.push({ kind: m, ref: `${v.title} · ${t.n}`, text: `${t.artist} – ${t.title}` });
      }
    }
    return out;
  });
  counts = computed(() => {
    let done = 0, verify = 0, failed = 0;
    for (const v of this.volumes()) for (const t of v.tracks) {
      const m = this.mark(v.title, t);
      if (m === 'done') done++; else if (m === 'verify') verify++; else if (m === 'failed') failed++;
    }
    return { done, verify, failed };
  });

  constructor() {
    effect(() => {
      this.items();
      queueMicrotask(() => this.list()?.nativeElement.lastElementChild?.scrollIntoView({ block: 'end' }));
    });
    // cuando cambia el volumen activo, la ventana de pestanas se centra en el
    effect(() => {
      const i = this.activeIndex();
      const n = this.volumes().length;
      if (i >= 0) this.windowStart.set(Math.max(0, Math.min(i - Math.floor(WINDOW / 2), n - WINDOW)));
    });
    // viniendo de la caja abierta: las dos mitades crecen hasta las columnas
    afterNextRender(() => { if (history.state?.opened) this.animateEntry(); });
  }

  ngOnInit() {
    // la ficha ya se cargo al seleccionar el disco; se refresca igualmente por si cambio
    const cached = this.api.infoCache.get(this.name());
    if (cached) this.info.set(cached);
    this.refreshInfo(!cached);

    if (this.api.running()) this.runState.set('running');
    this.sub = this.api.events().subscribe(e => this.apply(e));

    // Sincronizacion periodica con Google Sheets cada 5 segundos
    this.syncPoll = setInterval(() => {
      if (this.isGoogle() && this.runState() === 'idle' && !document.hidden) {
        this.refreshInfo(false);
      }
    }, 5000);
  }

  ngOnDestroy() {
    this.ensureStopped();
    this.sub?.unsubscribe();
    if (this.editTimer) { clearTimeout(this.editTimer); this.flushEdits(); }
    if (this.poll) clearInterval(this.poll);
    if (this.syncPoll) clearInterval(this.syncPoll);
  }

  private ensureStopped() {
    if (this.runState() === 'running' || this.api.running()) {
      this.stoppedByUser = true;
      this.api.running.set(false);
      this.runState.set('idle');
      this.api.stop().subscribe();
    }
  }

  cover() {
    return `/api/playlists/${encodeURIComponent(this.name())}/cover`;
  }

  // marca de un tema: lo que ha pasado en esta ejecucion o, si no, lo que dice la hoja
  mark(vol: string, t: Track): Mark {
    const live = this.marks().get(`${vol}|${t.row}`);
    if (live !== undefined) return live;
    if (!t.marked) return '';
    if (t.status.includes('verify')) return 'verify';
    if (t.status.includes('Downloaded')) return 'done';
    if (t.status.includes('Failed')) return 'failed';
    return '';
  }

  markedIn(tracks: Track[]) {
    return tracks.filter(t => t.marked).length;
  }

  pick(title: string) {
    this.picked.set(title);
  }

  shiftWindow(d: number) {
    const n = this.volumes().length;
    this.windowStart.update(s => Math.max(0, Math.min(s + d * WINDOW, n - WINDOW)));
  }

  run() {
    this.items.set([]);
    this.marks.set(new Map());
    this.processed.set(0);
    this.summary.set('');
    this.stoppedByUser = false;
    this.picked.set(null);
    this.api.run(this.name(), this.format(), this.quality()).subscribe(() => {
      this.api.running.set(true);
      this.runState.set('running');
    });
  }

  stop() {
    this.stoppedByUser = true;
    this.api.stop().subscribe();
    // el backend tarda en parar; cuando /status diga que no corre, pasamos a terminado
    this.poll = setInterval(() => this.api.status().subscribe(s => {
      if (!s.running) { clearInterval(this.poll); this.finish(); }
    }), 1000);
  }

  copyLog() {
    this.api.log().subscribe(log => navigator.clipboard.writeText(log));
  }

  // vuelta a la estanteria: para cualquier ejecucion activa y cierra la caja
  back() {
    this.ensureStopped();
    this.api.go(['/'], { selected: this.name(), closing: true });
  }

  confirmDelete = signal(false);
  deleting = signal(false);
  deleteError = signal('');

  remove() {
    this.deleteError.set('');
    this.confirmDelete.set(true);
  }

  cancelRemove() {
    if (!this.deleting()) this.confirmDelete.set(false);
  }

  confirmRemove() {
    if (this.deleting()) return;
    this.deleting.set(true);
    this.deleteError.set('');
    this.api.deletePlaylist(this.name()).subscribe({
      next: () => { this.api.playlistsStale.set(true); this.router.navigateByUrl('/'); },
      error: e => { this.deleting.set(false); this.deleteError.set(e.error?.detail ?? 'Could not delete'); },
    });
  }

  private finish() {
    if (this.runState() !== 'running') return;
    this.api.running.set(false);
    this.runState.set('finished');
    this.current.set(null);
    // lo que se quedo a medias (Stop) vuelve a mostrar el estado de la hoja
    this.marks.update(map => new Map([...map].filter(([, m]) => m !== 'busy')));
    this.api.summary().subscribe(t => this.summary.set(t));
    // la hoja ya tiene los estados nuevos: refrescamos contadores y la lista de playlists
    this.refreshInfo(false);
    this.api.playlistsStale.set(true);
  }

  private apply(e: LogEvent) {
    const id = JSON.stringify(e.song_id);
    const time = new Date().toLocaleTimeString('en-GB');
    if (e.kind === 'song' && e.song_id) {
      const [vol, row] = e.song_id;
      this.current.set({ vol, song: e.text.replace(/^\[[^\]]*\]\s*/, '') });
      this.setMark(vol, row, 'busy');
      this.items.update(i => [...i, { id, time, text: e.text, status: '', tag: null }]);
    } else if (e.kind === 'status' && e.song_id) {
      const [vol, row] = e.song_id;
      if (e.tag === 'done') { this.setMark(vol, row, e.text.includes('verify') ? 'verify' : 'done'); this.processed.update(n => n + 1); }
      else if (e.tag === 'failed' || e.tag === 'error') { this.setMark(vol, row, 'failed'); this.processed.update(n => n + 1); }
      this.items.update(i => i.map(item => item.id === id ? { ...item, status: e.text, tag: e.tag } : item));
    } else if (e.kind === 'line') {
      this.items.update(i => [...i, { id: null, time, text: e.text, status: '', tag: e.tag }]);
      if (e.text.startsWith('Finished') || e.text.startsWith('Stopped')) this.finish();
    }
  }

  private setMark(vol: string, row: number, m: Mark) {
    this.marks.update(map => { const next = new Map(map); next.set(`${vol}|${row}`, m); return next; });
  }

  // FLIP: el libreto arranca donde estaba la tapa abierta (a la izquierda del centro) y la
  // bandeja donde estaba la caja (a la derecha); cada uno crece hasta su sitio definitivo.
  private animateEntry() {
    const W = window.innerWidth, H = window.innerHeight;
    const from = (el: HTMLElement | undefined, left: number) => {
      if (!el) return;
      const r = el.getBoundingClientRect();
      const s = 420 / r.width, sy = 420 / r.height;
      const dx = left - r.left, dy = (H / 2 - 210) - r.top;
      el.animate([{ transform: `translate(${dx}px, ${dy}px) scale(${s}, ${sy})` }, { transform: 'none' }],
        { duration: 450, easing: 'cubic-bezier(.2,.7,.2,1)', fill: 'backwards' });
    };
    from(this.booklet()?.nativeElement, W / 2 - 420);
    from(this.tray()?.nativeElement, W / 2);
    document.querySelector('app-page')?.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 300, easing: 'linear' });
    for (const sel of ['app-page .top', 'app-page .bottom', '.col-right .info'])
      document.querySelector(sel)?.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 450, easing: 'linear' });
  }

  toggleTrack(volTitle: string, track: Track) {
    if (this.runState() === 'running') return;
    const nextMarked = !track.marked;

    // 1. Actualizacion optimista en la senal info() y en la cache
    this.info.update(curr => {
      if (!curr) return curr;
      const volumes = curr.volumes.map(v => {
        if (v.title !== volTitle) return v;
        return {
          ...v,
          tracks: v.tracks.map(t => t.row === track.row ? { ...t, marked: nextMarked } : t),
        };
      });
      // recalcular contadores globales de la ficha
      let marked = 0, downloaded = 0;
      for (const v of volumes) {
        for (const t of v.tracks) {
          if (t.marked) {
            marked++;
            if (t.status.includes('Downloaded')) downloaded++;
          }
        }
      }
      const updated = { ...curr, volumes, marked, downloaded };
      this.api.infoCache.set(this.name(), updated);
      return updated;
    });

    // 2. Encolar para enviar a Google/Xlsx tras 500 ms sin clics
    this.pendingEdits.set(`${volTitle}|${track.row}`, { volume: volTitle, row: track.row, marked: nextMarked });
    clearTimeout(this.editTimer);
    this.editTimer = setTimeout(() => this.flushEdits(), 500);
  }

  private flushEdits() {
    if (!this.pendingEdits.size) return;
    const edits = [...this.pendingEdits.values()];
    this.pendingEdits.clear();
    this.inFlightEdits++;
    this.api.updateTracks(this.name(), edits).subscribe({
      next: () => {
        this.inFlightEdits--;
      },
      error: () => {
        this.inFlightEdits--;
        // si falla Google, recargamos la ficha real de la hoja para no desincronizar
        this.refreshInfo(false);
      }
    });
  }

  private refreshInfo(clearOnError: boolean) {
    // Si hay cambios locales sin guardar o enviandose, esperamos al siguiente ciclo para no pisarlos
    if (this.pendingEdits.size > 0 || this.inFlightEdits > 0) return;

    this.api.info(this.name()).subscribe({
      next: fresh => {
        if (this.pendingEdits.size > 0 || this.inFlightEdits > 0) return;
        const curr = this.info();
        // Solo actualizamos la senal si algo cambio de verdad
        if (!curr || JSON.stringify(curr) !== JSON.stringify(fresh)) {
          this.info.set(fresh);
          this.api.infoCache.set(this.name(), fresh);
        }
      },
      error: () => {
        if (clearOnError) this.info.set(null);
      }
    });
  }
}
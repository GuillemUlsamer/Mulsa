import { Injectable, inject, signal } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { Router } from '@angular/router';
import { Observable } from 'rxjs';

export interface Playlist { 
    name: string;
    cover_url: string | null;
    year: string;
    volumes: number;
    source: 'google' | 'xlsx';
}

export interface Track {
    n: string;
    row: number;
    artist: string;
    title: string;
    marked: boolean;
    status: string;
}

export interface PlaylistInfo {
    volumes: { title: string; album: string; tracks: Track[] }[];
    marked: number;
    downloaded: number;
    back_cover: boolean;
}

export interface Settings {
    configured: boolean;
    soulseek_username: string;
    music_dir: string;
    share_dir: string;
    listen_port: number;
    credentials_file: string;
    drive_folder: string;
}

export interface LogEvent {
    kind: 'song' | 'status' | 'line';
    song_id: [string, number] | null;
    text: string;
    tag: string | null;
}

export interface DiscogsSearchResult {
    id: number;
    title: string;
    year: string;
    thumb: string;
    format: string[];
    is_master?: boolean;
}

export interface LibraryTrack {
    path: string;
    artist: string;
    title: string;
    duration: number;
    album: string;
    year: string;
    genre: string;
    ext: string;
}

export interface AlbumInfo {
    found: boolean;
    id?: number;
    title: string;
    artist?: string;
    series?: string;
    year?: string;
    country?: string;
    label?: string;
    catno?: string;
    genres?: string[];
    styles?: string[];
    format?: string;
    total_tracks?: number;
    discogs_url?: string;
    has_cover?: boolean;
    has_back_cover?: boolean;
}

export interface ArtistAlias {
    id?: number;
    name: string;
}

export interface ArtistInfo {
    found: boolean;
    id?: number;
    name: string;
    realname?: string;
    origin?: string;
    born?: string;
    died?: string;
    aliases?: ArtistAlias[];
    groups?: string[];
    unified_names?: string[];
    discogs_url?: string;
    has_photo?: boolean;
}

export interface ArtistRecommendation {
    found: boolean;
    id?: number;
    is_master?: boolean;
    title?: string;
    artist?: string;
    year?: string;
    kind?: string;
    total_tracks?: number;
    label?: string;
    has_cover?: boolean;
    discogs_url?: string;
}

export interface AliasSyncStatus {
    running: boolean;
    done: number;
    total: number;
    current: string;
    identities: Record<string, string[]>;
}

@Injectable({ providedIn: 'root' })
export class Api {
    private http = inject(HttpClient);
    private router = inject(Router);

    go(commands: any[], state?: object) {
        const page = document.querySelector('app-page');
        const nav = () => this.router.navigate(commands, state ? { state } : undefined);
        const anim = page?.animate([{ opacity: 1 }, { opacity: 0 }], { duration: 120, easing: 'linear', fill: 'forwards' });
        if (anim) anim.onfinish = nav; else nav();
    }
    private base = '/api';
    playlistsCache = signal<Playlist[]>([]);
    playlistsStale = signal(false);
    running = signal(false);
    infoCache = new Map<string, PlaylistInfo>();

    playlistsQuick(){
        return this.http.get<Playlist[]>(`${this.base}/playlists`, { params: { details: false } });
    }
    header(name: string){
        return this.http.get<{cover_url: string | null, year: string, volumes: number}>(`${this.base}/playlists/${encodeURIComponent(name)}/header`);
    }
    playlists(){
        return this.http.get<Playlist[]>(`${this.base}/playlists`);
    }
    settings(){
        return this.http.get<Settings>(`${this.base}/settings`);
    }
    summary(){
        return this.http.get(`${this.base}/summary`, { responseType: 'text' });
    }
    log(){
        return this.http.get(`${this.base}/log`, { responseType: 'text' });
    }
    saveSettings(body: Omit<Settings, 'configured' | 'drive_folder'> & {soulseek_password: string}) {
        return this.http.post(`${this.base}/settings`, body);
    }
    run(name: string, format: 'mp3' | 'flac' = 'mp3', quality: 'normal' | 'high' = 'normal'){
        return this.http.post(`${this.base}/run/${encodeURIComponent(name)}`, { format, quality });
    }
    stop(){
        return this.http.post(`${this.base}/stop`, null);
    }
    status(){
        return this.http.get<{running: boolean}>(`${this.base}/status`);
    }
    pickFolder(){
        return this.http.post<{path: string}>(`${this.base}/pick-folder`, null);
    }
    pickFile(){
        return this.http.post<{path: string}>(`${this.base}/pick-file`, null);
    }
    importXlsx(){ 
        return this.http.post<{name: string | null}>(`${this.base}/playlists/import`, {});
    }
    googleStatus(){ 
        return this.http.get<{connected: boolean}>(`${this.base}/auth/google`); 
    }
    info(name: string) {
        return this.http.get<PlaylistInfo>(`${this.base}/playlists/${encodeURIComponent(name)}/info`);
    }
    deletePlaylist(name: string) {
        return this.http.delete(`${this.base}/playlists/${encodeURIComponent(name)}`);
    }
    renamePlaylist(name: string, newName: string) {
        return this.http.patch<{name: string}>(`${this.base}/playlists/${encodeURIComponent(name)}`, { name: newName });
    }
    volumes(name: string) {
        return this.http.get<{url: string, volumes: string[]}>(`${this.base}/playlists/${encodeURIComponent(name)}/volumes`);
    }
    newPlaylist(name: string, volumes: number) {
        return this.http.post<{name: string}>(`${this.base}/playlists/new`, { name, volumes });
    }
    setupPlaylist(name: string, volumes: number) {
        return this.http.post(`${this.base}/playlists/${encodeURIComponent(name)}/setup`, { volumes });
    }
    addVolume(name: string) {
        return this.http.post<{volume: string}>(`${this.base}/playlists/${encodeURIComponent(name)}/volumes/add`, {});
    }
    deleteVolume(name: string, volume: string) {
        return this.http.delete(`${this.base}/playlists/${encodeURIComponent(name)}/volumes/${encodeURIComponent(volume)}`);
    }
    importList(name: string, list_id: string) {
        return this.http.post(`${this.base}/playlists/${encodeURIComponent(name)}/import-list`, { list_id });
    }
    importReleases(name: string, release_ids: (string | number)[]) {
        return this.http.post(`${this.base}/playlists/${encodeURIComponent(name)}/import-releases`, { release_ids });
    }
    discogsSearch(query: string, type = 'release', page = 1) {
        return this.http.get<{results: DiscogsSearchResult[], page: number, pages: number}>(`${this.base}/discogs/search`, { params: { q: query, type, page } });
    }
    discogsSeries(releaseId: number, page = 1) {
        return this.http.get<{series: string, results: DiscogsSearchResult[], page: number, pages: number}>(`${this.base}/discogs/series/${releaseId}`, { params: { page } });
    }
    discogsMaster(masterId: number) {
        return this.http.get<{id: number}>(`${this.base}/discogs/master/${masterId}`);
    }
    importRelease(name: string, volume: string, release_id: string) {
        return this.http.post(`${this.base}/playlists/${encodeURIComponent(name)}/import-release`, { volume, release_id });
    }
    openUrl(url: string) {
        const full = !url
            ? ''
            : url.startsWith('http://') || url.startsWith('https://')
                ? url
                : `https://www.discogs.com${url.startsWith('/') ? '' : '/'}${url}`;
        return this.http.post('/api/open-url', { url: full });
    }
    openPicker(origin: string, mode?: 'folder') {
        return this.http.post(`${this.base}/picker/open`, mode ? { origin, mode } : { origin });
    }
    clearDriveFolder() {
        return this.http.delete(`${this.base}/settings/drive-folder`);
    }
    googleLogin(){ 
        return this.http.post(`${this.base}/auth/google`, {}); 
    }
    googleLogout(){ 
        return this.http.delete(`${this.base}/auth/google`); 
    }
    updateTracks(name: string, edits: { volume: string; row: number; marked: boolean }[]) {
        return this.http.patch(`${this.base}/playlists/${encodeURIComponent(name)}/tracks`, { edits });
    }
    library() {
        return this.http.get<LibraryTrack[]>(`${this.base}/library`);
    }
    playTrack(path: string) {
        return this.http.post(`${this.base}/library/play`, { path });
    }
    albumInfo(name: string, artist = '', playlist = '') {
        let matchedPlaylist = playlist;
        if (!matchedPlaylist) {
            const albLow = name.trim().toLowerCase();
            for (const p of this.playlistsCache()) {
                const pLow = p.name.trim().toLowerCase();
                if (pLow && (albLow === pLow || albLow.startsWith(pLow + ' ') || albLow.startsWith(pLow + ' -') || albLow.startsWith(pLow + ':'))) {
                    if (p.name.length > matchedPlaylist.length) {
                        matchedPlaylist = p.name;
                    }
                }
            }
        }
        return this.http.get<AlbumInfo>(`${this.base}/library/album`, {
            params: { name, artist, playlist: matchedPlaylist }
        });
    }
    albumCoverUrl(name: string) {
        return `${this.base}/library/album/cover?name=${encodeURIComponent(name)}`;
    }
    albumBackCoverUrl(name: string) {
        return `${this.base}/library/album/back-cover?name=${encodeURIComponent(name)}`;
    }
    artistInfo(name: string, artistId?: number) {
        const params: Record<string, string> = { name };
        if (artistId) params['artist_id'] = String(artistId);
        return this.http.get<ArtistInfo>(`${this.base}/library/artist`, { params });
    }
    artistIdentities() {
        return this.http.get<Record<string, string[]>>(`${this.base}/library/artist-identities`);
    }
    artistPhotoUrl(name: string) {
        return `${this.base}/library/artist/photo?name=${encodeURIComponent(name)}`;
    }
    artistRecommend(name: string, artistId?: number, excludeIds: number[] = []) {
        const params: Record<string, string> = { name };
        if (artistId) params['artist_id'] = String(artistId);
        if (excludeIds.length) params['exclude'] = excludeIds.join(',');
        return this.http.get<ArtistRecommendation>(`${this.base}/library/artist/recommend`, { params });
    }
    artistRecCoverUrl(id: number) {
        return `${this.base}/library/artist/rec-cover?id=${id}`;
    }
    syncArtistIdentities() {
        return this.http.post<AliasSyncStatus>(`${this.base}/library/artist-identities/sync`, {});
    }
    artistIdentitiesSyncStatus() {
        return this.http.get<AliasSyncStatus>(`${this.base}/library/artist-identities/sync`);
    }
    events(): Observable<LogEvent> {
        return new Observable(subscriber => {
            const source = new EventSource(`${this.base}/events`);
            source.onmessage = e => {
                subscriber.next(JSON.parse(e.data));
            };
            source.onerror = () => {
                console.warn('events stream reconnecting...');
            };
            return () => source.close();
        });
    }
}
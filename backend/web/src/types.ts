// Mirrors backend/app/schemas.py

export type SearchResult = {
  type: "artist" | "album" | "track";
  foreignId: string;
  title: string;
  artist?: string | null;
  year?: number | null;
  albumType?: string | null;
  imageUrl?: string | null;
  inLibrary: boolean;
  requested: boolean;
  albumForeignId?: string | null;
  albumTitle?: string | null;
  artistForeignId?: string | null; // albums: open the artist page
};

// "Because you have X" — an artist not in the library, and the library artists
// that led to it.
export type Recommendation = {
  artist: SearchResult; // type "artist", foreignId = MBID
  because: string[];
  score: number;
};

export type Recommendations = {
  enabled: boolean;
  building: boolean; // first build after startup still running
  items: Recommendation[];
  updatedAt?: string | null;
};

export type Pipeline = {
  stage: string;
  stageIndex: number;
  stages: string[];
  percent: number;
  trackFiles: number;
  trackCount: number;
  detail: string;
  failed: boolean;
  stuck: boolean;
};

export type MusicRequest = {
  id: number;
  type: string;
  foreignId: string;
  title: string;
  artist?: string | null;
  imageUrl?: string | null;
  status: string; // pending | downloading | available | failed | error
  createdAt: string;
  pipeline?: Pipeline | null;
  requestedBy?: string | null; // username; only sent to admins
  // Batch grouping (whole artist / imported playlist). Ready/total include cleared rows.
  batchId?: number | null;
  batchTitle?: string | null;
  batchKind?: string | null; // artist | playlist
  batchReady?: number | null;
  batchTotal?: number | null;
  releaseForeignId?: string | null;
  editionLabel?: string | null; // "14-track edition"
  availableAt?: string | null;
  failureReason?: string | null;
  hidden?: boolean; // cleared from the list — History only
};

export type Edition = {
  key: string;
  trackCount: number;
  mediumCount: number;
  formats: string[];
  countries: string[];
  year?: number | null;
  releaseCount: number;
  representativeReleaseId: string;
  recommended: boolean;
  hint?: string | null;
  label: string; // "14 tracks · CD, Vinyl · 1965"
  shortLabel: string; // "14-track edition"
};

export type RequestEvent = { status: string; at: string; detail?: string | null };

export type HistoryPage = {
  items: MusicRequest[];
  page: number;
  pageSize: number;
  total: number;
};

export type Me = { username: string; role: string };

export type User = { id: number; username: string; role: string; createdAt: string };

export type Track = {
  position: number;
  title: string;
  durationMs?: number | null;
  mediumNumber: number;
};

export type DiscoverCategories = {
  genres: string[];
  decades: number[];
};

export type AppSettings = {
  quality?: string | null; // "mp3" | "flac"; null when the Soularr adapter is off
  ntfyTopic?: string | null;
  ntfyUrl?: string | null;
};

export type ServiceLink = { name: string; url: string };

export type ActionResult = { ok: boolean; message?: string | null };

export type StatsOut = {
  total: number;
  available: number;
  pending: number;
  downloading: number;
  failed: number;
  // History (every request incl. cleared). Optional: older servers omit them.
  allTime?: number;
  successRate?: number | null; // 0..1
  medianHoursToAvailable?: number | null;
  p90HoursToAvailable?: number | null;
  byMonth?: { month: string; requested: number; available: number; failed: number }[];
  failureReasons?: { reason: string; n: number }[];
  topArtists?: { artist: string; n: number }[];
  byUser?: { username: string; requested: number; available: number; failed: number }[] | null;
};

// Request a whole artist.
export type ArtistScope = "studio" | "albums_eps" | "everything";

export type RequestAllPreview = {
  scope: ArtistScope;
  artist?: string | null;
  total: number;
  alreadyInLibrary: number;
  alreadyRequested: number;
  toRequest: number;
  titles: string[];
  scopes: Partial<Record<ArtistScope, number>>;
};

export type RequestAllOut = {
  ok: boolean;
  message?: string | null;
  batchId?: number | null;
  requested: number;
  alreadyInLibrary: number;
  alreadyRequested: number;
};

// --- Playlist import ---
export type ImportSources = {
  spotify: boolean; // server has SPOTIFY_CLIENT_ID/SECRET
  listenbrainz: boolean;
  text: boolean;
  csv: boolean;
  maxTracks: number;
};

export type ImportAlbum = SearchResult & {
  tracksMatched: number;
  trackTitles: string[];
};

export type ImportResult = {
  title: string;
  source: string; // spotify | listenbrainz | csv | text
  sourceUrl?: string | null;
  totalTracks: number;
  albums: ImportAlbum[];
  unmatched: string[];
  notice?: string | null;
};

export type ImportJob = {
  jobId: string;
  state: "running" | "done" | "error";
  progress: { done: number; total: number };
  result?: ImportResult | null;
  error?: string | null;
};

export type ImportConfirmOut = { batchId?: number | null; queued: number; skipped: number };

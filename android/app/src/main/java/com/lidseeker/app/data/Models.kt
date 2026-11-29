package com.lidseeker.app.data

import kotlinx.serialization.Serializable

@Serializable
data class LoginRequest(val username: String, val password: String)

@Serializable
data class TokenResponse(val token: String)

@Serializable
data class SearchResult(
    val type: String,            // "artist" | "album" | "track"
    val foreignId: String,
    val title: String,
    val artist: String? = null,
    val year: Int? = null,
    val albumType: String? = null,
    val imageUrl: String? = null,
    val inLibrary: Boolean = false,
    val requested: Boolean = false,
    // Track-only: the parent album a song belongs to.
    val albumForeignId: String? = null,
    val albumTitle: String? = null,
    // Album-only: the artist's id, so tapping an album opens its artist page.
    val artistForeignId: String? = null,
)

@Serializable
data class RequestBody(
    val type: String,
    val foreignId: String,
    // Track-only: the album a song request should add.
    val albumForeignId: String? = null,
    val mode: String? = null,    // reserved for the single-track path
    // The edition (release MBID) to download; null → the server's recommended one.
    val releaseForeignId: String? = null,
)

/** One edition of an album: its releases grouped by track + disc count. */
@Serializable
data class Edition(
    val key: String,
    val trackCount: Int,
    val mediumCount: Int = 1,
    val formats: List<String> = emptyList(),
    val countries: List<String> = emptyList(),
    val year: Int? = null,
    val releaseCount: Int = 1,
    val representativeReleaseId: String,
    val recommended: Boolean = false,
    val hint: String? = null,
    val label: String,                 // "14 tracks · CD, Vinyl · 1965"
    val shortLabel: String = "",       // "14-track edition"
)

@Serializable
data class EditionBody(val releaseForeignId: String)

@Serializable
data class Pipeline(
    val stage: String,           // requested | searching | downloading | importing | available
    val stageIndex: Int,         // position within `stages`
    val stages: List<String>,    // ordered stage keys for the stepper
    val percent: Float = 0f,     // overall album completion
    val trackFiles: Int = 0,
    val trackCount: Int = 0,
    val detail: String = "",     // human-readable current-stage line
    val failed: Boolean = false, // a download/import failed — offer retry
    val stuck: Boolean = false,  // no source found for a long time — offer retry
)

@Serializable
data class MusicRequest(
    val id: Int,
    val type: String,
    val foreignId: String,
    val title: String,
    val artist: String? = null,
    val imageUrl: String? = null,
    val status: String,          // pending | downloading | available | error
    val createdAt: String,
    val pipeline: Pipeline? = null,
    val requestedBy: String? = null,       // username; only sent to admins
    // Batch grouping (whole artist / imported playlist). Ready/total include cleared rows.
    val batchId: Int? = null,
    val batchTitle: String? = null,
    val batchKind: String? = null,         // artist | playlist
    val batchReady: Int? = null,
    val batchTotal: Int? = null,
    val releaseForeignId: String? = null,
    val editionLabel: String? = null,      // "14-track edition"
    val availableAt: String? = null,
    val failureReason: String? = null,
    val hidden: Boolean = false,           // cleared from the list — History only
)

@Serializable
data class RequestEvent(val status: String, val at: String, val detail: String? = null)

@Serializable
data class HistoryPage(
    val items: List<MusicRequest> = emptyList(),
    val page: Int = 1,
    val pageSize: Int = 50,
    val total: Int = 0,
)

/** "Because you have X": an artist not in the library + the owned artists that led to it. */
@Serializable
data class Recommendation(
    val artist: SearchResult,            // type "artist", foreignId = MBID
    val because: List<String> = emptyList(),
    val score: Double = 0.0,
)

@Serializable
data class Recommendations(
    val enabled: Boolean = true,
    val building: Boolean = false,       // first build after server start still running
    val items: List<Recommendation> = emptyList(),
    val updatedAt: String? = null,
)

@Serializable
data class DiscoverCategories(
    val genres: List<String> = emptyList(),
    val decades: List<Int> = emptyList(),
)

@Serializable
data class Track(
    val position: Int,
    val title: String,
    val durationMs: Int? = null,
    val mediumNumber: Int = 1,
)

@Serializable
data class ServiceLink(val name: String, val url: String)

@Serializable
data class ActionResult(val ok: Boolean = true, val message: String? = null)

@Serializable
data class AppSettings(
    val quality: String? = null,         // "mp3" | "flac"; null when the Soularr adapter is off
    val ntfyTopic: String? = null,
    val ntfyUrl: String? = null,
)

@Serializable
data class SettingsBody(val quality: String)

@Serializable
data class PasswordChangeBody(val currentPassword: String, val newPassword: String)

@Serializable
data class StatsOut(
    val total: Int,
    val available: Int,
    val pending: Int,
    val downloading: Int,
    val failed: Int,
    // History — every request incl. cleared ones. Defaults keep older servers working.
    val allTime: Int = 0,
    val successRate: Double? = null,          // 0..1
    val medianHoursToAvailable: Double? = null,
    val p90HoursToAvailable: Double? = null,
    val byMonth: List<MonthStat> = emptyList(),
    val failureReasons: List<ReasonCount> = emptyList(),
    val topArtists: List<ArtistCount> = emptyList(),
    val byUser: List<UserStat>? = null,       // admins only
)

@Serializable
data class MonthStat(val month: String, val requested: Int, val available: Int, val failed: Int)

@Serializable
data class ReasonCount(val reason: String, val n: Int)

@Serializable
data class ArtistCount(val artist: String, val n: Int)

@Serializable
data class UserStat(val username: String, val requested: Int, val available: Int, val failed: Int)

// --- Request a whole artist ---------------------------------------------------
/** scope: "studio" | "albums_eps" | "everything". */
@Serializable
data class RequestAllBody(val scope: String, val includeFuture: Boolean)

@Serializable
data class RequestAllPreview(
    val scope: String,
    val artist: String? = null,
    val total: Int = 0,
    val alreadyInLibrary: Int = 0,
    val alreadyRequested: Int = 0,
    val toRequest: Int = 0,
    val titles: List<String> = emptyList(),
    /** toRequest per scope, so each option can show its count. */
    val scopes: Map<String, Int> = emptyMap(),
)

@Serializable
data class RequestAllResult(
    val ok: Boolean = true,
    val message: String? = null,
    val batchId: Int? = null,
    val requested: Int = 0,
    val alreadyInLibrary: Int = 0,
    val alreadyRequested: Int = 0,
)

// --- Playlist import ---------------------------------------------------------

@Serializable
data class ImportSources(
    val spotify: Boolean = false,       // server has SPOTIFY_CLIENT_ID/SECRET
    val listenbrainz: Boolean = true,
    val text: Boolean = true,
    val csv: Boolean = true,
    val maxTracks: Int = 500,
)

@Serializable
data class ImportPreviewBody(val text: String)

@Serializable
data class ImportAlbum(
    val type: String = "album",
    val foreignId: String,
    val title: String,
    val artist: String? = null,
    val year: Int? = null,
    val albumType: String? = null,
    val imageUrl: String? = null,
    val inLibrary: Boolean = false,
    val requested: Boolean = false,
    val tracksMatched: Int = 1,
    val trackTitles: List<String> = emptyList(),
) {
    /** Owned or already requested → shown, but can't be ticked. */
    val locked: Boolean get() = inLibrary || requested
}

@Serializable
data class ImportResult(
    val title: String,
    val source: String,                 // spotify | listenbrainz | csv | text
    val sourceUrl: String? = null,
    val totalTracks: Int = 0,
    val albums: List<ImportAlbum> = emptyList(),
    val unmatched: List<String> = emptyList(),
    val notice: String? = null,
)

@Serializable
data class ImportProgress(val done: Int = 0, val total: Int = 0)

@Serializable
data class ImportJob(
    val jobId: String,
    val state: String,                  // running | done | error
    val progress: ImportProgress = ImportProgress(),
    val result: ImportResult? = null,
    val error: String? = null,
)

@Serializable
data class ImportConfirmBody(val jobId: String, val foreignIds: List<String>)

@Serializable
data class ImportConfirmOut(val batchId: Int? = null, val queued: Int = 0, val skipped: Int = 0)

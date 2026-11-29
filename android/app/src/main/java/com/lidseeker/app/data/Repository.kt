package com.lidseeker.app.data

import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.first

/**
 * Single source of truth for connection config and Lidseeker API calls.
 * Holds the base URL + token in memory (read by the OkHttp interceptor) and
 * mirrors them to [Settings] for persistence.
 */
class Repository(private val settings: Settings) {
    @Volatile private var baseUrl: String = ""
    @Volatile private var token: String = ""

    // Emits when the server rejects our token (401) so the UI can bounce to Login.
    private val _authExpired = MutableSharedFlow<Unit>(extraBufferCapacity = 1)
    val authExpired: SharedFlow<Unit> = _authExpired

    private val api: ApiService = ApiClient.create(
        configProvider = { ConnConfig(baseUrl, token) },
        onUnauthorized = {
            // Runs on an OkHttp thread: drop the in-memory token immediately and
            // signal the UI (which clears the persisted token + navigates).
            token = ""
            _authExpired.tryEmit(Unit)
        },
    )

    /** Load persisted config once at startup. */
    suspend fun bootstrap() {
        baseUrl = settings.serverUrl.first()
        token = settings.token.first()
    }

    fun hasServer(): Boolean = baseUrl.isNotEmpty()
    fun isLoggedIn(): Boolean = token.isNotEmpty()
    fun currentServerUrl(): String = baseUrl

    suspend fun saveServerUrl(url: String) {
        settings.setServerUrl(url)
        baseUrl = url.trim().trimEnd('/')
    }

    suspend fun login(username: String, password: String) {
        val res = api.login(LoginRequest(username, password))
        token = res.token
        settings.setToken(res.token)
    }

    suspend fun logout() {
        token = ""
        settings.clearToken()
    }

    suspend fun search(term: String, type: String): List<SearchResult> =
        api.search(term, type)

    suspend fun artistAlbums(foreignId: String): List<SearchResult> =
        api.artistAlbums(foreignId)

    suspend fun similarArtists(foreignId: String): List<SearchResult> =
        api.similarArtists(foreignId)

    suspend fun recommendations(): Recommendations = api.recommendations()
    suspend fun requestAllPreview(foreignId: String, scope: String): RequestAllPreview =
        api.requestAllPreview(foreignId, scope)

    suspend fun requestAll(foreignId: String, scope: String, includeFuture: Boolean): RequestAllResult =
        api.requestAll(foreignId, RequestAllBody(scope, includeFuture))

    suspend fun albumTracks(foreignId: String): List<Track> =
        api.albumTracks(foreignId)

    suspend fun request(
        type: String,
        foreignId: String,
        albumForeignId: String? = null,
        releaseForeignId: String? = null,
    ): MusicRequest =
        api.request(
            RequestBody(type, foreignId, albumForeignId = albumForeignId,
                releaseForeignId = releaseForeignId),
        )

    /** An album's editions, the recommended one first. */
    suspend fun albumEditions(foreignId: String): List<Edition> = api.albumEditions(foreignId)

    /** Switch a not-yet-available request to another edition and search again. */
    suspend fun changeEdition(id: Int, releaseForeignId: String): ActionResult =
        api.changeEdition(id, EditionBody(releaseForeignId))

    suspend fun requests(): List<MusicRequest> = api.requests()

    suspend fun services(): List<ServiceLink> = api.services()

    suspend fun forceSoularr(): ActionResult = api.forceSoularr()

    suspend fun discover(genre: String? = null, decade: Int? = null): List<SearchResult> =
        api.discover(genre, decade)

    suspend fun discoverCategories(genre: String? = null, decade: Int? = null): DiscoverCategories =
        api.discoverCategories(genre, decade)

    suspend fun deleteRequest(id: Int): ActionResult = api.deleteRequest(id)

    suspend fun retryRequest(id: Int): ActionResult = api.retryRequest(id)

    suspend fun getSettings(): AppSettings = api.getSettings()

    suspend fun setQuality(quality: String): ActionResult = api.putSettings(SettingsBody(quality))

    suspend fun changePassword(current: String, newPassword: String): ActionResult =
        api.changePassword(PasswordChangeBody(current, newPassword))

    suspend fun clearAvailable(): ActionResult = api.clearAvailable()

    suspend fun searchRequestNow(id: Int): ActionResult = api.searchRequestNow(id)

    suspend fun stats(): StatsOut = api.stats()

    /** Every request incl. cleared ones, newest first, 50 a page. */
    suspend fun history(status: String? = null, q: String? = null, page: Int = 1): HistoryPage =
        api.history(status, q?.takeIf { it.isNotBlank() }, page)

    suspend fun requestEvents(id: Int): List<RequestEvent> = api.requestEvents(id)

    suspend fun importSources(): ImportSources = api.importSources()

    /** Start resolving a playlist link / pasted lines / CSV text; poll [importJob]. */
    suspend fun importPreview(text: String): ImportJob = api.importPreview(ImportPreviewBody(text))

    suspend fun importJob(jobId: String): ImportJob = api.importJob(jobId)

    suspend fun importConfirm(jobId: String, foreignIds: List<String>): ImportConfirmOut =
        api.importConfirm(ImportConfirmBody(jobId, foreignIds))
}

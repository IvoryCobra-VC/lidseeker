package com.lidseeker.app.data

import retrofit2.http.Body
import retrofit2.http.DELETE
import retrofit2.http.GET
import retrofit2.http.PUT
import retrofit2.http.POST
import retrofit2.http.Path
import retrofit2.http.Query

interface ApiService {
    @POST("api/auth/login")
    suspend fun login(@Body body: LoginRequest): TokenResponse

    @GET("api/search")
    suspend fun search(
        @Query("term") term: String,
        @Query("type") type: String,
    ): List<SearchResult>

    @GET("api/artist/{foreignId}/albums")
    suspend fun artistAlbums(@Path("foreignId") foreignId: String): List<SearchResult>

    @GET("api/artist/{foreignId}/similar")
    suspend fun similarArtists(@Path("foreignId") foreignId: String): List<SearchResult>

    @GET("api/recommendations")
    suspend fun recommendations(): Recommendations
    @GET("api/artist/{foreignId}/request-all/preview")
    suspend fun requestAllPreview(
        @Path("foreignId") foreignId: String,
        @Query("scope") scope: String,
    ): RequestAllPreview

    @POST("api/artist/{foreignId}/request-all")
    suspend fun requestAll(
        @Path("foreignId") foreignId: String,
        @Body body: RequestAllBody,
    ): RequestAllResult

    @GET("api/album/{foreignId}/tracks")
    suspend fun albumTracks(@Path("foreignId") foreignId: String): List<Track>

    @GET("api/album/{foreignId}/editions")
    suspend fun albumEditions(@Path("foreignId") foreignId: String): List<Edition>

    @POST("api/requests/{id}/edition")
    suspend fun changeEdition(@Path("id") id: Int, @Body body: EditionBody): ActionResult

    @POST("api/request")
    suspend fun request(@Body body: RequestBody): MusicRequest

    @GET("api/requests")
    suspend fun requests(): List<MusicRequest>

    @GET("api/services")
    suspend fun services(): List<ServiceLink>

    @POST("api/soularr/run")
    suspend fun forceSoularr(): ActionResult

    @GET("api/discover")
    suspend fun discover(
        @Query("genre") genre: String? = null,
        @Query("decade") decade: Int? = null,
    ): List<SearchResult>

    @GET("api/discover/categories")
    suspend fun discoverCategories(
        @Query("genre") genre: String? = null,
        @Query("decade") decade: Int? = null,
    ): DiscoverCategories

    @DELETE("api/requests/{id}")
    suspend fun deleteRequest(@Path("id") id: Int): ActionResult

    @POST("api/requests/{id}/retry")
    suspend fun retryRequest(@Path("id") id: Int): ActionResult

    @GET("api/settings")
    suspend fun getSettings(): AppSettings

    @PUT("api/settings")
    suspend fun putSettings(@Body body: SettingsBody): ActionResult

    @PUT("api/me/password")
    suspend fun changePassword(@Body body: PasswordChangeBody): ActionResult

    @POST("api/requests/clear-available")
    suspend fun clearAvailable(): ActionResult

    @POST("api/requests/{id}/search-now")
    suspend fun searchRequestNow(@Path("id") id: Int): ActionResult

    @GET("api/stats")
    suspend fun stats(): StatsOut

    @GET("api/requests/history")
    suspend fun history(
        @Query("status") status: String? = null,
        @Query("q") q: String? = null,
        @Query("page") page: Int = 1,
    ): HistoryPage

    @GET("api/requests/{id}/events")
    suspend fun requestEvents(@Path("id") id: Int): List<RequestEvent>

    @GET("api/import/sources")
    suspend fun importSources(): ImportSources

    @POST("api/import/preview")
    suspend fun importPreview(@Body body: ImportPreviewBody): ImportJob

    @GET("api/import/{jobId}")
    suspend fun importJob(@Path("jobId") jobId: String): ImportJob

    @POST("api/import/confirm")
    suspend fun importConfirm(@Body body: ImportConfirmBody): ImportConfirmOut
}

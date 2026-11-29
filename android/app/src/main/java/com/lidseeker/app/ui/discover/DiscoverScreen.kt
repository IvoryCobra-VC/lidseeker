package com.lidseeker.app.ui.discover

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.AutoAwesome
import androidx.compose.material.icons.filled.CloudOff
import androidx.compose.material.icons.filled.Explore
import androidx.compose.material.icons.filled.TravelExplore
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import androidx.lifecycle.viewmodel.compose.viewModel
import com.lidseeker.app.data.DiscoverCategories
import com.lidseeker.app.data.Recommendations
import com.lidseeker.app.data.Repository
import com.lidseeker.app.data.SearchResult
import com.lidseeker.app.data.Track
import com.lidseeker.app.ui.EditionChooser
import com.lidseeker.app.ui.EditionSheet
import com.lidseeker.app.ui.ExpandableAlbumCard
import com.lidseeker.app.ui.FullScreenState
import com.lidseeker.app.ui.LoadingState
import com.lidseeker.app.ui.MediaRow
import com.lidseeker.app.ui.PullToRefresh
import com.lidseeker.app.ui.RequestButton
import com.lidseeker.app.ui.repoFactory
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

/** "Because you have A, B" — the subtitle under a recommended artist. */
fun becauseLine(because: List<String>): String? =
    if (because.isEmpty()) null else "Because you have ${because.joinToString(", ")}"

/** How often to re-ask while the server is still building its first list. */
internal const val RECS_POLL_MS = 4_000L

class DiscoverViewModel(private val repo: Repository) : ViewModel() {
    var items by mutableStateOf<List<SearchResult>>(emptyList())
        private set
    var loading by mutableStateOf(true)
        private set
    var error by mutableStateOf<String?>(null)
        private set
    var categories by mutableStateOf(DiscoverCategories())
        private set
    var genre by mutableStateOf<String?>(null)     // active genre filter
        private set
    var decade by mutableStateOf<Int?>(null)       // active decade filter
        private set
    val requestState = mutableStateMapOf<String, String>()

    // "For you" — recommended artists instead of the album feed.
    var forYou by mutableStateOf(false)
        private set
    var recs by mutableStateOf<Recommendations?>(null)
        private set
    var recsError by mutableStateOf<String?>(null)
        private set
    private var recsJob: Job? = null

    // Edition picker shown before requesting an album with several editions.
    val editions = EditionChooser(viewModelScope) { repo.albumEditions(it) }

    /** First load — skipped when returning to the tab with a list already shown. */
    fun start() { if (items.isEmpty()) load() }

    /** "For you" chip: switch to recommendations (genre/decade don't apply there). */
    fun toggleForYou() {
        forYou = !forYou
        if (forYou) loadRecommendations() else recsJob?.cancel()
    }

    /** Fetch recommendations; while the server is still building, poll until it's done. */
    fun loadRecommendations() {
        recsJob?.cancel()
        recsJob = viewModelScope.launch {
            while (true) {
                try {
                    val r = repo.recommendations()
                    recs = r
                    recsError = null
                    if (!r.building || !forYou) break
                } catch (e: Exception) {
                    recsError = e.message ?: "Couldn't load recommendations"
                    break
                }
                delay(RECS_POLL_MS)
            }
        }
    }

    suspend fun albumTracks(foreignId: String): List<Track> = repo.albumTracks(foreignId)

    /** Toggle a genre chip; keeps any active decade so filters combine. */
    fun toggleGenre(g: String) {
        genre = if (genre == g) null else g
        load()
    }

    /** Toggle a decade chip; keeps any active genre so filters combine. */
    fun toggleDecade(d: Int) {
        decade = if (decade == d) null else d
        load()
    }

    /** "New" chip — clear both filters back to the newest feed. */
    fun clearFilters() {
        if (forYou) {
            forYou = false
            recsJob?.cancel()
        }
        if (genre == null && decade == null) return
        genre = null
        decade = null
        load()
    }

    fun load() {
        viewModelScope.launch {
            loading = true
            try {
                items = repo.discover(genre, decade)
                error = null
            } catch (e: Exception) {
                error = e.message ?: "Couldn't load Discover"
            } finally {
                loading = false
            }
        }
        // Re-narrow the chips to combinations available under the current filters.
        viewModelScope.launch {
            runCatching { repo.discoverCategories(genre, decade) }
                .onSuccess { categories = it }
        }
    }

    /** Awaitable reload of the current feed — used by pull-to-refresh. */
    suspend fun refreshNow() {
        try {
            items = repo.discover(genre, decade)
            error = null
        } catch (e: Exception) {
            error = e.message ?: "Couldn't load Discover"
        }
        runCatching { repo.discoverCategories(genre, decade) }
            .onSuccess { categories = it }
    }

    /** Request button: choose the edition first (skipped when there's only one). */
    fun request(r: SearchResult) {
        requestState[r.foreignId] = "loading"
        editions.start(
            key = r.foreignId,
            albumForeignId = r.foreignId,
            title = listOfNotNull(r.title, r.artist).joinToString(" · "),
        ) { release -> submit(r, release) }
    }

    fun cancelEdition() {
        editions.dismiss()?.let { requestState.remove(it) }
    }

    private fun submit(r: SearchResult, releaseForeignId: String?) {
        requestState[r.foreignId] = "loading"
        viewModelScope.launch {
            requestState[r.foreignId] = try {
                val res = repo.request("album", r.foreignId, releaseForeignId = releaseForeignId)
                if (res.status == "error") "error" else "done"
            } catch (e: Exception) {
                "error"
            }
        }
    }
}

@Composable
fun DiscoverScreen(
    modifier: Modifier = Modifier,
    onArtistClick: (foreignId: String, name: String) -> Unit = { _, _ -> },
) {
    val vm: DiscoverViewModel = viewModel(factory = repoFactory { DiscoverViewModel(it) })
    LaunchedEffect(Unit) { vm.start() }
    val filtered = vm.genre != null || vm.decade != null
    vm.editions.prompt?.let { prompt ->
        EditionSheet(prompt = prompt, onPick = vm.editions::pick, onDismiss = vm::cancelEdition)
    }

    Column(modifier.fillMaxSize()) {
        CategoryChips(
            categories = vm.categories,
            selectedGenre = vm.genre,
            selectedDecade = vm.decade,
            forYou = vm.forYou,
            onForYou = vm::toggleForYou,
            onNew = vm::clearFilters,
            onToggleGenre = vm::toggleGenre,
            onToggleDecade = vm::toggleDecade,
        )
        when {
            vm.forYou -> ForYouList(vm, onArtistClick)
            vm.loading -> LoadingState()
            vm.error != null && vm.items.isEmpty() -> FullScreenState(
                icon = Icons.Filled.CloudOff,
                title = "Couldn't load Discover",
                message = vm.error,
                iconTint = MaterialTheme.colorScheme.error,
                actionLabel = "Try again",
                onAction = vm::load,
            )
            vm.items.isEmpty() -> FullScreenState(
                icon = Icons.Filled.Explore,
                title = if (filtered) "Nothing in this category" else "Nothing new yet",
                message = if (filtered)
                    "No unowned albums here right now. Try another genre or decade."
                else
                    "New releases from artists in your library will show up here.",
            )
            else -> PullToRefresh(onRefresh = { vm.refreshNow() }) {
                LazyColumn(
                    Modifier.fillMaxSize(),
                    contentPadding = PaddingValues(horizontal = 16.dp, vertical = 12.dp),
                    verticalArrangement = Arrangement.spacedBy(10.dp),
                ) {
                    items(vm.items, key = { it.foreignId }) { a ->
                        // Chevron shows the track list; tapping the row opens the artist.
                        ExpandableAlbumCard(
                            imageUrl = a.imageUrl,
                            title = a.title,
                            subtitle = listOfNotNull(a.artist, a.year?.toString())
                                .joinToString(" · "),
                            loadTracks = { vm.albumTracks(a.foreignId) },
                            onRowClick = a.artistForeignId?.let { id ->
                                { onArtistClick(id, a.artist ?: a.title) }
                            },
                            trailing = {
                                RequestButton(
                                    inLibrary = a.inLibrary,
                                    requested = a.requested,
                                    state = vm.requestState[a.foreignId],
                                    onClick = { vm.request(a) },
                                )
                            },
                        )
                    }
                }
            }
        }
    }
}

/** Recommended artists ("Because you have …"); tapping one opens its artist page. */
@Composable
private fun ForYouList(vm: DiscoverViewModel, onArtistClick: (String, String) -> Unit) {
    val recs = vm.recs
    when {
        recs == null && vm.recsError != null -> FullScreenState(
            icon = Icons.Filled.CloudOff,
            title = "Couldn't load recommendations",
            message = vm.recsError,
            iconTint = MaterialTheme.colorScheme.error,
            actionLabel = "Try again",
            onAction = vm::loadRecommendations,
        )
        recs == null -> LoadingState()
        recs.items.isEmpty() && recs.building -> FullScreenState(
            icon = Icons.Filled.TravelExplore,
            title = "Finding artists for you…",
            message = "Looking for artists similar to the ones in your library. " +
                "This takes a minute the first time.",
        )
        recs.items.isEmpty() -> FullScreenState(
            icon = Icons.Filled.AutoAwesome,
            title = if (recs.enabled) "No recommendations yet" else "Recommendations are off",
            message = if (recs.enabled)
                "Once you have some music downloaded, artists similar to it will show up here."
            else
                "Recommendations are turned off on this server.",
        )
        else -> PullToRefresh(onRefresh = { vm.loadRecommendations() }) {
            LazyColumn(
                Modifier.fillMaxSize(),
                contentPadding = PaddingValues(horizontal = 16.dp, vertical = 12.dp),
                verticalArrangement = Arrangement.spacedBy(10.dp),
            ) {
                items(recs.items, key = { it.artist.foreignId }) { rec ->
                    Card(
                        colors = CardDefaults.cardColors(
                            containerColor = MaterialTheme.colorScheme.surfaceContainer,
                        ),
                    ) {
                        MediaRow(
                            imageUrl = rec.artist.imageUrl,
                            title = rec.artist.title,
                            subtitle = becauseLine(rec.because),
                            onClick = { onArtistClick(rec.artist.foreignId, rec.artist.title) },
                        )
                    }
                }
            }
        }
    }
}

/**
 * Horizontal row of browse chips: For you, New, then decades, then top genres. A
 * decade and a genre can be active at once (they AND together); "New" clears both.
 * Genre/decade chips are hidden while "For you" is on — they don't apply to it.
 */
@Composable
private fun CategoryChips(
    categories: DiscoverCategories,
    selectedGenre: String?,
    selectedDecade: Int?,
    forYou: Boolean,
    onForYou: () -> Unit,
    onNew: () -> Unit,
    onToggleGenre: (String) -> Unit,
    onToggleDecade: (Int) -> Unit,
) {
    LazyRow(
        contentPadding = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
        horizontalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        item(key = "foryou") {
            FilterChip(
                selected = forYou,
                onClick = onForYou,
                label = { Text("For you") },
            )
        }
        item(key = "new") {
            FilterChip(
                selected = !forYou && selectedGenre == null && selectedDecade == null,
                onClick = onNew,
                label = { Text("New") },
            )
        }
        if (forYou) return@LazyRow
        items(categories.decades, key = { "d$it" }) { d ->
            FilterChip(
                selected = selectedDecade == d,
                onClick = { onToggleDecade(d) },
                label = { Text("${d}s") },
            )
        }
        items(categories.genres, key = { "g$it" }) { g ->
            FilterChip(
                selected = selectedGenre == g,
                onClick = { onToggleGenre(g) },
                label = { Text(g) },
            )
        }
    }
}

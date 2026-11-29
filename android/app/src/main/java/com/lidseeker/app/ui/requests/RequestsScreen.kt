package com.lidseeker.app.ui.requests

import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.FilterChip
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Album
import androidx.compose.material.icons.filled.CloudOff
import androidx.compose.material.icons.filled.DeleteOutline
import androidx.compose.material.icons.filled.ExpandLess
import androidx.compose.material.icons.filled.ExpandMore
import androidx.compose.material.icons.filled.History
import androidx.compose.material.icons.filled.Inbox
import androidx.compose.material.icons.filled.Search
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.SegmentedButton
import androidx.compose.material3.SegmentedButtonDefaults
import androidx.compose.material3.SingleChoiceSegmentedButtonRow
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.ViewModel
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import androidx.lifecycle.viewModelScope
import androidx.lifecycle.viewmodel.compose.viewModel
import com.lidseeker.app.data.MusicRequest
import com.lidseeker.app.data.RequestEvent
import com.lidseeker.app.data.Repository
import com.lidseeker.app.data.ServiceLink
import com.lidseeker.app.data.StatsOut
import com.lidseeker.app.ui.AppCard
import com.lidseeker.app.ui.EditionPrompt
import com.lidseeker.app.ui.EditionSheet
import com.lidseeker.app.ui.FullScreenState
import com.lidseeker.app.ui.LoadingState
import com.lidseeker.app.ui.MediaRow
import com.lidseeker.app.ui.PullToRefresh
import com.lidseeker.app.ui.StatusChip
import com.lidseeker.app.ui.repoFactory
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

class RequestsViewModel(private val repo: Repository) : ViewModel() {
    var items by mutableStateOf<List<MusicRequest>>(emptyList())
        private set
    var services by mutableStateOf<List<ServiceLink>>(emptyList())
        private set
    var stats by mutableStateOf<StatsOut?>(null)
        private set
    var loading by mutableStateOf(true)
        private set
    var error by mutableStateOf<String?>(null)
        private set
    // Per-request search: tracks which request id is currently being searched.
    var searchingId by mutableStateOf<Int?>(null)
        private set
    var retryingId by mutableStateOf<Int?>(null)
        private set
    var actionMessage by mutableStateOf<String?>(null)
        private set
    // Status timelines for expanded rows; a null value means "loading".
    var events by mutableStateOf<Map<Int, List<RequestEvent>?>>(emptyMap())
        private set
    // Batch headers the user has opened.
    var expandedBatches by mutableStateOf<Set<Int>>(emptySet())
        private set

    // --- History tab (every request incl. cleared ones) ---
    var showingHistory by mutableStateOf(false)
        private set
    var history by mutableStateOf<List<MusicRequest>>(emptyList())
        private set
    var historyTotal by mutableIntStateOf(0)
        private set
    var historyLoading by mutableStateOf(false)
        private set
    var historyError by mutableStateOf<String?>(null)
        private set
    var historyStatus by mutableStateOf<String?>(null)
        private set
    var historyQuery by mutableStateOf("")
    private var historyPage = 1

    // "Change edition" sheet for a not-yet-available album request.
    var editionPrompt by mutableStateOf<EditionPrompt?>(null)
        private set
    private var editionRequestId: Int? = null

    fun consumeActionMessage() { actionMessage = null }

    /** Load the album's editions and open the sheet with the current one ticked. */
    fun openEditions(req: MusicRequest) {
        viewModelScope.launch {
            try {
                val list = repo.albumEditions(req.foreignId)
                if (list.isEmpty()) {
                    actionMessage = "No other editions found for this album."
                    return@launch
                }
                editionRequestId = req.id
                editionPrompt = EditionPrompt(
                    key = req.id.toString(),
                    title = listOfNotNull(req.title, req.artist).joinToString(" · "),
                    editions = list,
                    current = req.releaseForeignId,
                )
            } catch (e: Exception) {
                actionMessage = "Couldn't load editions: ${e.message ?: "try again"}"
            }
        }
    }

    fun dismissEditions() {
        editionPrompt = null
        editionRequestId = null
    }

    fun changeEdition(releaseForeignId: String) {
        val id = editionRequestId ?: return
        dismissEditions()
        viewModelScope.launch {
            actionMessage = try {
                repo.changeEdition(id, releaseForeignId).message ?: "Edition changed."
            } catch (e: Exception) {
                "Couldn't change edition: ${e.message ?: "try again"}"
            }
            refresh()
        }
    }

    fun toggleBatch(id: Int) {
        expandedBatches = if (id in expandedBatches) expandedBatches - id else expandedBatches + id
    }

    /** Fetch (or re-fetch) a request's timeline; keeps the old one while reloading. */
    fun loadEvents(id: Int) {
        if (id !in events) events = events + (id to null)
        viewModelScope.launch {
            runCatching { repo.requestEvents(id) }
                .onSuccess { events = events + (id to it) }
                .onFailure { if (events[id] == null) events = events + (id to emptyList()) }
        }
    }

    fun setHistoryMode(on: Boolean) {
        showingHistory = on
        if (on) loadHistory(1)
    }

    fun setHistoryFilter(status: String?) {
        historyStatus = status
        loadHistory(1)
    }

    fun searchHistory() = loadHistory(1)

    fun loadMoreHistory() {
        if (!historyLoading && history.size < historyTotal) loadHistory(historyPage + 1)
    }

    private fun loadHistory(page: Int) {
        historyLoading = true
        viewModelScope.launch {
            try {
                val res = repo.history(historyStatus, historyQuery.trim(), page)
                history = if (page == 1) res.items else history + res.items
                historyTotal = res.total
                historyPage = page
                historyError = null
            } catch (e: Exception) {
                historyError = e.message ?: "Couldn't load history"
            } finally {
                historyLoading = false
            }
        }
    }

    fun retry(id: Int) {
        if (retryingId != null) return
        retryingId = id
        viewModelScope.launch {
            actionMessage = try {
                repo.retryRequest(id).message ?: "Retrying…"
            } catch (e: Exception) {
                "Couldn't retry: ${e.message ?: "try again"}"
            }
            retryingId = null
            refresh()
        }
    }

    fun remove(id: Int) {
        viewModelScope.launch {
            actionMessage = try {
                repo.deleteRequest(id).message ?: "Removed."
            } catch (e: Exception) {
                "Couldn't remove: ${e.message ?: "try again"}"
            }
            refresh()
        }
    }

    fun searchNow(id: Int) {
        if (searchingId != null) return
        searchingId = id
        viewModelScope.launch {
            actionMessage = try {
                repo.searchRequestNow(id).message ?: "Searching now…"
            } catch (e: Exception) {
                "Couldn't start search: ${e.message ?: "try again"}"
            } finally {
                searchingId = null
            }
            refresh()
        }
    }

    fun refresh(initial: Boolean = false) {
        viewModelScope.launch {
            if (initial) loading = true
            refreshNow()
            loading = false
        }
    }

    /** Awaitable fetch used by pull-to-refresh so the spinner stays until done. */
    suspend fun refreshNow() {
        try {
            items = repo.requests()
            stats = runCatching { repo.stats() }.getOrNull()
            error = null
        } catch (e: Exception) {
            error = e.message ?: "Failed to load requests"
        }
    }

    fun loadServices() {
        viewModelScope.launch {
            runCatching { repo.services() }.onSuccess { services = it }
        }
    }
}

/** Status filter chips for the Requests list (they double as the status counts). */
private enum class ReqFilter(val label: String, val matches: (String) -> Boolean) {
    ALL("All", { true }),
    ACTIVE("In progress", { it == "pending" || it == "downloading" }),
    AVAILABLE("Ready", { it == "available" }),
    PROBLEMS("Failed", { it == "failed" || it == "error" }),
}

@Composable
fun RequestsScreen(modifier: Modifier = Modifier) {
    val vm: RequestsViewModel = viewModel(factory = repoFactory { RequestsViewModel(it) })
    val lifecycleOwner = LocalLifecycleOwner.current
    val snackbarHostState = remember { SnackbarHostState() }

    LaunchedEffect(Unit) {
        vm.loadServices()
        vm.refresh(initial = true)
    }
    // Poll only while the screen is visible; 15 s is enough given the SSE push on web.
    LaunchedEffect(lifecycleOwner) {
        lifecycleOwner.repeatOnLifecycle(Lifecycle.State.STARTED) {
            while (true) {
                delay(15_000)
                vm.refresh()
            }
        }
    }
    LaunchedEffect(vm.actionMessage) {
        vm.actionMessage?.let {
            snackbarHostState.showSnackbar(it)
            vm.consumeActionMessage()
        }
    }

    vm.editionPrompt?.let { prompt ->
        EditionSheet(
            prompt = prompt,
            confirmLabel = "Switch edition",
            onPick = vm::changeEdition,
            onDismiss = vm::dismissEditions,
        )
    }

    Box(modifier) {
        Column(Modifier.fillMaxSize()) {
            SingleChoiceSegmentedButtonRow(
                Modifier.fillMaxWidth().padding(start = 16.dp, end = 16.dp, top = 10.dp),
            ) {
                listOf(false to "Requests", true to "History").forEachIndexed { i, (history, label) ->
                    SegmentedButton(
                        selected = vm.showingHistory == history,
                        onClick = { vm.setHistoryMode(history) },
                        shape = SegmentedButtonDefaults.itemShape(i, 2),
                    ) { Text(label) }
                }
            }
            Box(Modifier.weight(1f)) {
                if (vm.showingHistory) HistoryList(vm) else ActiveList(vm)
            }
        }
        SnackbarHost(snackbarHostState, Modifier.align(Alignment.BottomCenter))
    }
}

@Composable
private fun ActiveList(vm: RequestsViewModel) {
    var filter by remember { mutableStateOf(ReqFilter.ALL) }
    when {
        vm.loading -> LoadingState(Modifier.fillMaxSize())
        vm.error != null && vm.items.isEmpty() -> FullScreenState(
            icon = Icons.Filled.CloudOff,
            title = "Couldn't load requests",
            message = vm.error,
            iconTint = MaterialTheme.colorScheme.error,
            actionLabel = "Try again",
            onAction = { vm.refresh(initial = true) },
            modifier = Modifier.fillMaxSize(),
        )
        vm.items.isEmpty() -> FullScreenState(
            icon = Icons.Filled.Inbox,
            title = "No requests yet",
            message = "Albums and artists you request will appear here, with live download " +
                "status. Cleared requests stay in History.",
            modifier = Modifier.fillMaxSize(),
        )
        else -> Column(Modifier.fillMaxSize()) {
            val counts = ReqFilter.entries.associateWith { f ->
                vm.items.count { f.matches(it.status) }
            }
            // Only worth showing once the list mixes statuses.
            if (vm.items.map { it.status }.distinct().size > 1) {
                LazyRow(
                    contentPadding = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    items(ReqFilter.entries.filter { it == ReqFilter.ALL || counts[it]!! > 0 }) { f ->
                        FilterChip(
                            selected = filter == f,
                            onClick = { filter = f },
                            label = { Text("${f.label} ${counts[f]}") },
                        )
                    }
                }
            }
            val entries = groupRequests(vm.items.filter { filter.matches(it.status) })
            PullToRefresh(
                onRefresh = { vm.refreshNow() },
                modifier = Modifier.weight(1f),
            ) {
                LazyColumn(
                    Modifier.fillMaxSize(),
                    contentPadding = PaddingValues(horizontal = 16.dp, vertical = 12.dp),
                    verticalArrangement = Arrangement.spacedBy(10.dp),
                ) {
                    entries.forEach { entry ->
                        when (entry) {
                            is RequestEntry.Single -> item(key = entry.key) {
                                ActiveRow(vm, entry.req)
                            }
                            is RequestEntry.Batch -> {
                                val open = entry.batchId in vm.expandedBatches
                                item(key = entry.key) {
                                    BatchHeader(entry, open) { vm.toggleBatch(entry.batchId) }
                                }
                                if (open) {
                                    items(entry.items, key = { "r${it.id}" }) { req ->
                                        ActiveRow(vm, req, Modifier.padding(start = 12.dp))
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun ActiveRow(vm: RequestsViewModel, req: MusicRequest, modifier: Modifier = Modifier) {
    RequestRow(
        req = req,
        services = vm.services,
        searchingId = vm.searchingId,
        onSearchNow = { vm.searchNow(req.id) },
        retrying = vm.retryingId == req.id,
        onRetry = { vm.retry(req.id) },
        onRemove = { vm.remove(req.id) },
        onChangeEdition = if (req.type == "album" && req.status != "available") {
            { vm.openEditions(req) }
        } else null,
        events = vm.events[req.id],
        onExpand = { vm.loadEvents(req.id) },
        modifier = modifier,
    )
}

/** Collapsible "Artist: X — 3/12 ready" header for a batch of requests. */
@Composable
private fun BatchHeader(entry: RequestEntry.Batch, open: Boolean, onToggle: () -> Unit) {
    AppCard(Modifier.fillMaxWidth()) {
        Column(
            Modifier
                .clickable(onClick = onToggle)
                .padding(horizontal = 14.dp, vertical = 12.dp),
        ) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Icon(
                    if (open) Icons.Filled.ExpandLess else Icons.Filled.ExpandMore,
                    contentDescription = if (open) "Collapse" else "Expand",
                    tint = MaterialTheme.colorScheme.onSurfaceVariant,
                )
                Spacer(Modifier.width(8.dp))
                Text(
                    entry.label,
                    style = MaterialTheme.typography.titleSmall,
                    fontWeight = FontWeight.SemiBold,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                    modifier = Modifier.weight(1f),
                )
                Text(
                    "${entry.ready}/${entry.total} ready",
                    style = MaterialTheme.typography.labelMedium,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
            }
            Spacer(Modifier.size(8.dp))
            LinearProgressIndicator(
                progress = { if (entry.total > 0) entry.ready.toFloat() / entry.total else 0f },
                modifier = Modifier.fillMaxWidth(),
                color = Color(0xFF22C55E),
            )
        }
    }
}

private val HISTORY_FILTERS = listOf(null to "All", "available" to "Available",
    "failed" to "Failed", "pending" to "Pending")

@Composable
private fun HistoryList(vm: RequestsViewModel) {
    Column(Modifier.fillMaxSize()) {
        OutlinedTextField(
            value = vm.historyQuery,
            onValueChange = { vm.historyQuery = it },
            placeholder = { Text("Search history") },
            leadingIcon = { Icon(Icons.Filled.Search, contentDescription = null) },
            singleLine = true,
            keyboardOptions = KeyboardOptions(imeAction = ImeAction.Search),
            keyboardActions = KeyboardActions(onSearch = { vm.searchHistory() }),
            modifier = Modifier.fillMaxWidth().padding(start = 16.dp, end = 16.dp, top = 10.dp),
        )
        LazyRow(
            contentPadding = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
            horizontalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            items(HISTORY_FILTERS) { (key, label) ->
                FilterChip(
                    selected = vm.historyStatus == key,
                    onClick = { vm.setHistoryFilter(key) },
                    label = { Text(label) },
                )
            }
        }
        when {
            vm.historyLoading && vm.history.isEmpty() -> LoadingState(Modifier.fillMaxSize())
            vm.historyError != null && vm.history.isEmpty() -> FullScreenState(
                icon = Icons.Filled.CloudOff,
                title = "Couldn't load history",
                message = vm.historyError,
                iconTint = MaterialTheme.colorScheme.error,
                actionLabel = "Try again",
                onAction = { vm.searchHistory() },
                modifier = Modifier.fillMaxSize(),
            )
            vm.history.isEmpty() -> FullScreenState(
                icon = Icons.Filled.History,
                title = "Nothing here",
                message = "Requests you make show up here, even after you clear them.",
                modifier = Modifier.fillMaxSize(),
            )
            else -> LazyColumn(
                Modifier.fillMaxSize(),
                contentPadding = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
                verticalArrangement = Arrangement.spacedBy(10.dp),
            ) {
                item {
                    Text(
                        "${vm.historyTotal} request${if (vm.historyTotal == 1) "" else "s"}",
                        style = MaterialTheme.typography.labelMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                }
                items(vm.history, key = { it.id }) { req ->
                    HistoryRow(req, vm.events[req.id]) { vm.loadEvents(req.id) }
                }
                if (vm.history.size < vm.historyTotal) {
                    item {
                        Box(Modifier.fillMaxWidth(), contentAlignment = Alignment.Center) {
                            OutlinedButton(
                                onClick = { vm.loadMoreHistory() },
                                enabled = !vm.historyLoading,
                            ) { Text(if (vm.historyLoading) "Loading…" else "Load more") }
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun HistoryRow(req: MusicRequest, events: List<RequestEvent>?, onExpand: () -> Unit) {
    var expanded by remember { mutableStateOf(false) }
    AppCard(Modifier.fillMaxWidth()) {
        Column(Modifier.fillMaxWidth()) {
            MediaRow(
                imageUrl = req.imageUrl,
                title = req.title.ifBlank { req.foreignId },
                subtitle = listOfNotNull(
                    req.artist,
                    formatWhen(req.createdAt).ifBlank { null },
                    req.batchId?.let { batchLabel(req.batchKind, req.batchTitle) },
                    if (req.hidden) "cleared" else null,
                    req.requestedBy?.let { "by $it" },
                ).joinToString(" · "),
                onClick = {
                    expanded = !expanded
                    if (expanded) onExpand()
                },
                trailing = { StatusChip(req.status) },
            )
            AnimatedVisibility(visible = expanded) {
                Column(Modifier.padding(horizontal = 16.dp, vertical = 12.dp)) {
                    req.failureReason?.let {
                        Text(it, style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.error,
                            modifier = Modifier.padding(bottom = 6.dp))
                    }
                    RequestTimeline(events)
                }
            }
        }
    }
}

@Composable
private fun RequestRow(
    req: MusicRequest,
    services: List<ServiceLink>,
    searchingId: Int?,
    onSearchNow: () -> Unit,
    retrying: Boolean,
    onRetry: () -> Unit,
    onRemove: () -> Unit,
    events: List<RequestEvent>?,
    onExpand: () -> Unit,
    modifier: Modifier = Modifier,
    onChangeEdition: (() -> Unit)? = null,
) {
    var expanded by remember { mutableStateOf(false) }
    var confirmRemove by remember { mutableStateOf(false) }

    if (confirmRemove) {
        AlertDialog(
            onDismissRequest = { confirmRemove = false },
            title = { Text("Remove request?") },
            text = {
                Text(
                    "“${req.title.ifBlank { req.foreignId }}” will be removed from your requests" +
                        " and unmonitored in Lidarr. This can't be undone.",
                )
            },
            confirmButton = {
                TextButton(onClick = {
                    confirmRemove = false
                    onRemove()
                }) {
                    Text("Remove", color = MaterialTheme.colorScheme.error)
                }
            },
            dismissButton = {
                TextButton(onClick = { confirmRemove = false }) { Text("Cancel") }
            },
        )
    }

    AppCard(modifier.fillMaxWidth()) {
        Column(Modifier.fillMaxWidth()) {
            MediaRow(
                imageUrl = req.imageUrl,
                title = req.title.ifBlank { req.foreignId },
                subtitle = listOfNotNull(
                    req.artist,
                    if (req.type == "artist") "Full discography" else null,
                    req.editionLabel,
                ).joinToString(" · "),
                onClick = {
                    expanded = !expanded
                    if (expanded) onExpand()
                },
                trailing = { StatusChip(req.status) },
            )
            AnimatedVisibility(visible = expanded) {
                Column {
                    HorizontalDivider(color = MaterialTheme.colorScheme.surfaceVariant)
                    req.pipeline?.let {
                        PipelineView(
                            pipeline = it,
                            services = services,
                            forcing = searchingId == req.id,
                            onForceSearch = onSearchNow,
                            retrying = retrying,
                            onRetry = onRetry,
                            showTimeline = true,
                            events = events,
                        )
                    }
                    onChangeEdition?.let {
                        TextButton(
                            onClick = it,
                            modifier = Modifier.padding(start = 8.dp),
                        ) {
                            Icon(
                                Icons.Filled.Album,
                                contentDescription = null,
                                modifier = Modifier.size(18.dp),
                            )
                            Spacer(Modifier.width(6.dp))
                            Text("Change edition")
                        }
                    }
                    TextButton(
                        onClick = { confirmRemove = true },
                        modifier = Modifier.padding(start = 8.dp, bottom = 4.dp),
                    ) {
                        Icon(
                            Icons.Filled.DeleteOutline,
                            contentDescription = null,
                            modifier = Modifier.size(18.dp),
                            tint = MaterialTheme.colorScheme.error,
                        )
                        Spacer(Modifier.width(6.dp))
                        Text("Remove request", color = MaterialTheme.colorScheme.error)
                    }
                }
            }
        }
    }
}

package com.lidseeker.app.ui.importer

import android.net.Uri
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.CheckCircle
import androidx.compose.material3.Button
import androidx.compose.material3.Checkbox
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import androidx.lifecycle.viewmodel.compose.viewModel
import com.lidseeker.app.data.ImportAlbum
import com.lidseeker.app.data.ImportConfirmOut
import com.lidseeker.app.data.ImportJob
import com.lidseeker.app.data.ImportSources
import com.lidseeker.app.data.Repository
import com.lidseeker.app.ui.AppCard
import com.lidseeker.app.ui.FullScreenState
import com.lidseeker.app.ui.MediaRow
import com.lidseeker.app.ui.repoFactory
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import retrofit2.HttpException

private const val POLL_MS = 1000L
// Same cap as the server's MAX_TEXT_CHARS; bigger files are refused up front.
private const val MAX_TEXT_CHARS = 200_000

class ImportViewModel(private val repo: Repository) : ViewModel() {
    var sources by mutableStateOf<ImportSources?>(null)
        private set
    var text by mutableStateOf("")
    var job by mutableStateOf<ImportJob?>(null)
        private set
    var selected by mutableStateOf<Set<String>>(emptySet())
        private set
    var error by mutableStateOf<String?>(null)
        private set
    var submitting by mutableStateOf(false)
        private set
    var confirmed by mutableStateOf<ImportConfirmOut?>(null)
        private set

    private var pollJob: Job? = null

    val running: Boolean get() = job?.state == "running"

    fun loadSources() {
        viewModelScope.launch {
            sources = runCatching { repo.importSources() }.getOrNull()
        }
    }

    fun start() {
        val input = text.trim()
        if (input.isEmpty() || running) return
        error = null
        confirmed = null
        job = null
        pollJob?.cancel()
        pollJob = viewModelScope.launch {
            try {
                var j = repo.importPreview(input)
                job = j
                while (j.state == "running") {
                    delay(POLL_MS)
                    j = repo.importJob(j.jobId)
                    job = j
                }
                val res = j.result
                if (j.state == "done" && res != null) {
                    selected = res.albums.filterNot { it.locked }.map { it.foreignId }.toSet()
                }
            } catch (e: Exception) {
                error = describe(e, "Import failed")
                job = null
            }
        }
    }

    fun toggle(album: ImportAlbum) {
        if (album.locked) return
        selected = if (album.foreignId in selected) selected - album.foreignId
        else selected + album.foreignId
    }

    fun confirm() {
        val j = job ?: return
        if (selected.isEmpty() || submitting) return
        submitting = true
        error = null
        viewModelScope.launch {
            try {
                confirmed = repo.importConfirm(j.jobId, selected.toList())
            } catch (e: Exception) {
                error = describe(e, "Request failed")
            } finally {
                submitting = false
            }
        }
    }

    fun loadFile(content: String?) {
        when {
            content == null -> error = "Couldn't read that file."
            content.length > MAX_TEXT_CHARS -> error = "That file is too big to import."
            else -> {
                text = content
                error = null
            }
        }
    }

    fun reset() {
        pollJob?.cancel()
        job = null
        confirmed = null
        error = null
        selected = emptySet()
    }

    private fun describe(e: Exception, fallback: String): String {
        if (e is HttpException) {
            val detail = runCatching {
                val body = e.response()?.errorBody()?.string().orEmpty()
                Json.parseToJsonElement(body).jsonObject["detail"]?.jsonPrimitive?.content
            }.getOrNull()
            if (!detail.isNullOrBlank()) return detail
        }
        return e.message ?: fallback
    }
}

private val SOURCE_LABEL = mapOf(
    "spotify" to "Spotify",
    "listenbrainz" to "ListenBrainz",
    "csv" to "CSV",
    "text" to "Pasted list",
)

private fun plural(n: Int, word: String) = "$n $word${if (n == 1) "" else "s"}"

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ImportScreen(onBack: () -> Unit, onOpenRequests: () -> Unit) {
    val vm: ImportViewModel = viewModel(factory = repoFactory { ImportViewModel(it) })
    LaunchedEffect(Unit) { vm.loadSources() }
    val context = LocalContext.current
    val picker = rememberLauncherForActivityResult(ActivityResultContracts.GetContent()) { uri: Uri? ->
        if (uri != null) {
            val content = runCatching {
                context.contentResolver.openInputStream(uri)?.use { s ->
                    s.bufferedReader().readText()
                }
            }.getOrNull()
            vm.loadFile(content)
        }
    }

    Scaffold(
        containerColor = MaterialTheme.colorScheme.background,
        topBar = {
            TopAppBar(
                title = { Text("Import playlist", fontWeight = FontWeight.Bold) },
                colors = TopAppBarDefaults.topAppBarColors(
                    containerColor = MaterialTheme.colorScheme.surfaceContainer,
                    titleContentColor = MaterialTheme.colorScheme.onSurface,
                    navigationIconContentColor = MaterialTheme.colorScheme.onSurface,
                ),
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "Back")
                    }
                },
            )
        },
    ) { inner ->
        val done = vm.confirmed
        val result = vm.job?.takeIf { it.state == "done" }?.result
        when {
            done != null -> FullScreenState(
                icon = Icons.Filled.CheckCircle,
                title = if (done.queued > 0) "Requested ${plural(done.queued, "album")}"
                else "Nothing new to request",
                message = if (done.skipped > 0)
                    "${done.skipped} skipped (already in your library or requested)." else null,
                actionLabel = "View requests",
                onAction = onOpenRequests,
                modifier = Modifier.fillMaxSize().padding(inner),
            )
            result == null -> Column(
                Modifier.fillMaxSize().padding(inner).padding(16.dp),
                verticalArrangement = Arrangement.spacedBy(12.dp),
            ) {
                val spotify = vm.sources?.spotify == true
                OutlinedTextField(
                    value = vm.text,
                    onValueChange = { vm.text = it },
                    enabled = !vm.running,
                    modifier = Modifier.fillMaxWidth().heightIn(min = 160.dp),
                    label = { Text("Playlist link or song list") },
                    placeholder = {
                        Text(
                            (if (spotify) "Spotify or ListenBrainz link" else "ListenBrainz link") +
                                ", or one per line:\nRadiohead - Airbag\nDaft Punk – Discovery",
                        )
                    },
                )
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    Button(onClick = { vm.start() }, enabled = !vm.running && vm.text.isNotBlank()) {
                        Text(if (vm.running) "Matching…" else "Find albums")
                    }
                    OutlinedButton(onClick = { picker.launch("text/*") }, enabled = !vm.running) {
                        Text("Load CSV…")
                    }
                }
                Text(
                    (if (vm.sources?.spotify == false) "Spotify links aren't set up on this server. " else "") +
                        "CSV needs an artist column plus a track or album column (Exportify works as-is). " +
                        "Up to ${vm.sources?.maxTracks ?: 500} tracks.",
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
                val job = vm.job
                if (job != null && job.state == "running") {
                    val p = job.progress
                    LinearProgressIndicator(
                        progress = { if (p.total > 0) p.done.toFloat() / p.total else 0f },
                        modifier = Modifier.fillMaxWidth(),
                    )
                    Text(
                        if (p.total > 0) "Matching tracks… ${p.done}/${p.total}" else "Reading playlist…",
                        style = MaterialTheme.typography.bodySmall,
                    )
                }
                val err = vm.error ?: job?.takeIf { it.state == "error" }?.error
                if (err != null) {
                    Text(err, color = MaterialTheme.colorScheme.error)
                }
            }
            else -> LazyColumn(
                modifier = Modifier.fillMaxSize().padding(inner),
                contentPadding = PaddingValues(16.dp),
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                item {
                    AppCard(Modifier.fillMaxWidth()) {
                        Column(Modifier.padding(14.dp)) {
                            Text(result.title, style = MaterialTheme.typography.titleMedium,
                                fontWeight = FontWeight.SemiBold)
                            Text(
                                "${SOURCE_LABEL[result.source] ?: result.source} · " +
                                    "${plural(result.totalTracks, "track")} → ${plural(result.albums.size, "album")}",
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                            )
                            result.notice?.let {
                                Text(it, style = MaterialTheme.typography.bodySmall)
                            }
                            vm.error?.let { Text(it, color = MaterialTheme.colorScheme.error) }
                            Spacer(Modifier.size(8.dp))
                            Row(
                                horizontalArrangement = Arrangement.spacedBy(8.dp),
                                verticalAlignment = Alignment.CenterVertically,
                            ) {
                                Button(
                                    onClick = { vm.confirm() },
                                    enabled = !vm.submitting && vm.selected.isNotEmpty(),
                                ) {
                                    Text(if (vm.submitting) "Requesting…" else "Request (${vm.selected.size})")
                                }
                                TextButton(onClick = { vm.reset() }) { Text("Start over") }
                            }
                        }
                    }
                }
                items(result.albums, key = { it.foreignId }) { album ->
                    AppCard(Modifier.fillMaxWidth().alpha(if (album.locked) 0.55f else 1f)) {
                        MediaRow(
                            imageUrl = album.imageUrl,
                            title = album.title,
                            subtitle = listOfNotNull(
                                album.artist,
                                album.year?.toString(),
                                "${plural(album.tracksMatched, "track")} from this playlist",
                            ).joinToString(" · "),
                            onClick = if (album.locked) null else ({ vm.toggle(album) }),
                            trailing = {
                                when {
                                    album.inLibrary -> Text("In library",
                                        style = MaterialTheme.typography.labelMedium)
                                    album.requested -> Text("Requested",
                                        style = MaterialTheme.typography.labelMedium)
                                    else -> Checkbox(
                                        checked = album.foreignId in vm.selected,
                                        onCheckedChange = { vm.toggle(album) },
                                    )
                                }
                            },
                        )
                    }
                }
                if (result.unmatched.isNotEmpty()) {
                    item {
                        AppCard(Modifier.fillMaxWidth()) {
                            Column(Modifier.padding(14.dp)) {
                                Text("Couldn't match ${result.unmatched.size}",
                                    fontWeight = FontWeight.SemiBold)
                                result.unmatched.take(200).forEach {
                                    Text("• $it", style = MaterialTheme.typography.bodySmall,
                                        color = MaterialTheme.colorScheme.onSurfaceVariant)
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}

package com.lidseeker.app.ui.detail

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.selection.selectableGroup
import androidx.compose.foundation.selection.toggleable
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.RadioButton
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import androidx.lifecycle.viewmodel.compose.viewModel
import com.lidseeker.app.data.Repository
import com.lidseeker.app.data.RequestAllPreview
import com.lidseeker.app.data.RequestAllResult
import com.lidseeker.app.ui.repoFactory
import kotlinx.coroutines.launch

/** A batch bigger than this needs a second, explicit confirmation. */
const val LARGE_BATCH = 25

data class ArtistScopeOption(val key: String, val label: String, val hint: String)

val ARTIST_SCOPES = listOf(
    ArtistScopeOption("studio", "Studio albums", "No live, compilations or remixes"),
    ArtistScopeOption("albums_eps", "Albums + EPs", "Studio albums and EPs"),
    ArtistScopeOption("everything", "Everything", "Every release listed, singles included"),
)

/** True when confirming should ask a second time first (big batch, not yet re-confirmed). */
fun needsSecondConfirm(toRequest: Int, alreadyConfirmed: Boolean): Boolean =
    toRequest > LARGE_BATCH && !alreadyConfirmed

/** "Request 14 releases (3 already in your library or requested)." */
fun requestAllSummary(p: RequestAllPreview): String {
    if (p.toRequest == 0) return "Nothing new to request — it's all in your library or already requested."
    val noun = if (p.toRequest == 1) "release" else "releases"
    val skipped = p.alreadyInLibrary + p.alreadyRequested
    val tail = if (skipped > 0) " ($skipped already in your library or requested)" else ""
    return "Request ${p.toRequest} $noun$tail."
}

class RequestAllViewModel(private val repo: Repository) : ViewModel() {
    var scope by mutableStateOf("studio")
        private set
    var includeFuture by mutableStateOf(false)
    var preview by mutableStateOf<RequestAllPreview?>(null)
        private set
    var counts by mutableStateOf<Map<String, Int>>(emptyMap())
        private set
    var error by mutableStateOf<String?>(null)
        private set
    var confirmLarge by mutableStateOf(false)
        private set
    var submitting by mutableStateOf(false)
        private set
    private var artistId = ""

    fun open(artistId: String) {
        this.artistId = artistId
        includeFuture = false          // asked each time, off by default
        confirmLarge = false
        submitting = false
        load("studio")
    }

    fun load(newScope: String) {
        scope = newScope
        preview = null
        confirmLarge = false
        error = null
        val forScope = newScope
        viewModelScope.launch {
            try {
                val p = repo.requestAllPreview(artistId, forScope)
                if (scope == forScope) {
                    preview = p
                    counts = p.scopes
                }
            } catch (e: Exception) {
                error = e.message ?: "Couldn't load the discography"
            }
        }
    }

    fun submit(onDone: (RequestAllResult) -> Unit) {
        val p = preview ?: return
        if (p.toRequest == 0 || submitting) return
        if (needsSecondConfirm(p.toRequest, confirmLarge)) {
            confirmLarge = true
            return
        }
        submitting = true
        viewModelScope.launch {
            try {
                onDone(repo.requestAll(artistId, scope, includeFuture))
            } catch (e: Exception) {
                error = e.message ?: "Request failed"
            } finally {
                submitting = false
            }
        }
    }
}

@Composable
fun RequestAllDialog(
    artistId: String,
    artistName: String,
    onDismiss: () -> Unit,
    onDone: (RequestAllResult) -> Unit,
) {
    val vm: RequestAllViewModel = viewModel(factory = repoFactory { RequestAllViewModel(it) })
    LaunchedEffect(artistId) { vm.open(artistId) }
    val p = vm.preview
    val toRequest = p?.toRequest ?: 0

    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text("Request all by $artistName") },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                Column(Modifier.selectableGroup()) {
                    ARTIST_SCOPES.forEach { s ->
                        Row(
                            Modifier
                                .fillMaxWidth()
                                .selectable(
                                    selected = vm.scope == s.key,
                                    onClick = { vm.load(s.key) },
                                    role = Role.RadioButton,
                                )
                                .padding(vertical = 4.dp),
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            RadioButton(selected = vm.scope == s.key, onClick = null)
                            Column(Modifier.padding(start = 8.dp)) {
                                val n = vm.counts[s.key]
                                Text(
                                    if (n != null) "${s.label} · $n" else s.label,
                                    fontWeight = FontWeight.Medium,
                                )
                                Text(
                                    s.hint,
                                    style = MaterialTheme.typography.bodySmall,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                                )
                            }
                        }
                    }
                }
                Row(
                    Modifier
                        .fillMaxWidth()
                        .toggleable(
                            value = vm.includeFuture,
                            onValueChange = { vm.includeFuture = it },
                            role = Role.Switch,
                        )
                        .padding(vertical = 6.dp),
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Text("Also get future releases", Modifier.weight(1f))
                    Switch(checked = vm.includeFuture, onCheckedChange = null)
                }
                val err = vm.error
                when {
                    err != null -> Text(err, color = MaterialTheme.colorScheme.error)
                    p == null -> Text(
                        "Checking the discography…",
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                    else -> Text(requestAllSummary(p))
                }
                if (vm.confirmLarge) {
                    Text(
                        "That's $toRequest releases — a lot to download. Tap again to confirm.",
                        color = MaterialTheme.colorScheme.error,
                    )
                }
            }
        },
        confirmButton = {
            TextButton(
                onClick = { vm.submit(onDone) },
                enabled = p != null && toRequest > 0 && !vm.submitting,
            ) {
                Text(
                    when {
                        vm.submitting -> "Requesting…"
                        vm.confirmLarge -> "Yes, request $toRequest"
                        toRequest > 0 -> "Request $toRequest"
                        else -> "Request"
                    },
                )
            }
        },
        dismissButton = { TextButton(onClick = onDismiss) { Text("Cancel") } },
    )
}

package com.lidseeker.app.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.selection.selectableGroup
import androidx.compose.material3.Button
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.RadioButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.lidseeker.app.data.Edition
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.launch

/** An open edition picker: which album, its editions, and the edition to preselect. */
data class EditionPrompt(
    val key: String,                 // the item the picker belongs to (result foreignId / request id)
    val title: String,
    val editions: List<Edition>,
    val current: String? = null,     // the request's chosen release, when changing
) {
    /** The release to tick initially: the current one, else the recommended edition. */
    val preselected: String?
        get() = (editions.firstOrNull { current != null && it.representativeReleaseId == current }
            ?: editions.firstOrNull { it.recommended }
            ?: editions.firstOrNull())?.representativeReleaseId
}

/**
 * The "fetch editions → request straight away or ask" step shared by every
 * single-album Request button. One edition (or a failed lookup) skips the sheet
 * and requests with the server default; several open [prompt].
 */
class EditionChooser(
    private val scope: CoroutineScope,
    private val load: suspend (albumForeignId: String) -> List<Edition>,
) {
    var prompt by mutableStateOf<EditionPrompt?>(null)
        private set
    private var onChosen: ((String?) -> Unit)? = null

    fun start(key: String, albumForeignId: String, title: String, onChosen: (String?) -> Unit) {
        scope.launch {
            val editions = try { load(albumForeignId) } catch (e: Exception) { emptyList() }
            if (editions.size <= 1) {
                onChosen(null)
            } else {
                this@EditionChooser.onChosen = onChosen
                prompt = EditionPrompt(key, title, editions)
            }
        }
    }

    /** The user picked an edition: close the sheet and run the request. */
    fun pick(releaseForeignId: String) {
        val cb = onChosen
        prompt = null
        onChosen = null
        cb?.invoke(releaseForeignId)
    }

    /** Sheet dismissed: returns the key it was open for (so callers can reset state). */
    fun dismiss(): String? {
        val key = prompt?.key
        prompt = null
        onChosen = null
        return key
    }
}

/** Bottom sheet listing an album's editions as a radio list, recommended preselected. */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun EditionSheet(
    prompt: EditionPrompt,
    onPick: (String) -> Unit,
    onDismiss: () -> Unit,
    confirmLabel: String = "Request",
) {
    val sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)
    var choice by remember(prompt) { mutableStateOf(prompt.preselected) }

    ModalBottomSheet(onDismissRequest = onDismiss, sheetState = sheetState) {
        Column(
            Modifier
                .fillMaxWidth()
                .padding(horizontal = 20.dp)
                .navigationBarsPadding(),
        ) {
            Text("Choose edition", style = MaterialTheme.typography.titleLarge)
            Text(
                prompt.title,
                style = MaterialTheme.typography.bodyMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
            LazyColumn(
                Modifier
                    .padding(top = 12.dp)
                    .heightIn(max = 420.dp)
                    .selectableGroup(),
                verticalArrangement = Arrangement.spacedBy(4.dp),
            ) {
                items(prompt.editions, key = { it.key }) { e ->
                    EditionRow(
                        edition = e,
                        selected = choice == e.representativeReleaseId,
                        onSelect = { choice = e.representativeReleaseId },
                    )
                }
            }
            Row(
                Modifier
                    .fillMaxWidth()
                    .padding(vertical = 12.dp),
                horizontalArrangement = Arrangement.End,
            ) {
                TextButton(onClick = onDismiss) { Text("Cancel") }
                Spacer(Modifier.width(8.dp))
                Button(onClick = { choice?.let(onPick) }, enabled = choice != null) {
                    Text(confirmLabel)
                }
            }
        }
    }
}

@Composable
private fun EditionRow(edition: Edition, selected: Boolean, onSelect: () -> Unit) {
    Row(
        Modifier
            .fillMaxWidth()
            .selectable(selected = selected, onClick = onSelect, role = Role.RadioButton)
            .padding(vertical = 8.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        RadioButton(selected = selected, onClick = null)
        Spacer(Modifier.width(12.dp))
        Column(Modifier.weight(1f)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(
                    edition.label,
                    style = MaterialTheme.typography.bodyLarge,
                    fontWeight = FontWeight.Medium,
                    modifier = Modifier.weight(1f, fill = false),
                )
                if (edition.recommended) {
                    Spacer(Modifier.width(8.dp))
                    Text(
                        "Recommended",
                        style = MaterialTheme.typography.labelSmall,
                        color = MaterialTheme.colorScheme.primary,
                        fontWeight = FontWeight.SemiBold,
                    )
                }
            }
            Text(
                editionDetail(edition),
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
        }
    }
}

/** Secondary line: "United Kingdom, United States · 4 releases". */
internal fun editionDetail(e: Edition): String = listOfNotNull(
    e.countries.takeIf { it.isNotEmpty() }?.joinToString(", "),
    "${e.releaseCount} release${if (e.releaseCount == 1) "" else "s"}",
).joinToString(" · ")

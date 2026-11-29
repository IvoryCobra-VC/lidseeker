package com.lidseeker.app.ui.requests

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.lidseeker.app.data.RequestEvent
import java.time.LocalDateTime
import java.time.OffsetDateTime
import java.time.ZoneId
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter
import java.util.Locale

private val ACCENT = Color(0xFF22C55E)

fun eventLabel(status: String): String = when (status) {
    "pending" -> "Requested"
    "downloading" -> "Downloading"
    "available" -> "Available"
    "failed" -> "Gave up"
    "error" -> "Error"
    else -> status.replaceFirstChar { it.uppercase() }
}

/** "14:02" today, "3 Nov 14:02" this year, else "3 Nov 2025"; "" if unparseable. */
fun formatWhen(
    iso: String,
    zone: ZoneId = ZoneId.systemDefault(),
    now: ZonedDateTime = ZonedDateTime.now(zone),
): String {
    val t = runCatching { OffsetDateTime.parse(iso).atZoneSameInstant(zone) }
        .recoverCatching { LocalDateTime.parse(iso).atZone(ZoneId.of("UTC")).withZoneSameInstant(zone) }
        .getOrNull() ?: return ""
    val time = t.format(DateTimeFormatter.ofPattern("HH:mm", Locale.getDefault()))
    return when {
        t.toLocalDate() == now.toLocalDate() -> time
        t.year == now.year -> t.format(DateTimeFormatter.ofPattern("d MMM", Locale.getDefault())) + " $time"
        else -> t.format(DateTimeFormatter.ofPattern("d MMM yyyy", Locale.getDefault()))
    }
}

/** A request's status history: "Requested 14:02 → Downloading 14:09 → Available 14:31". */
@OptIn(ExperimentalLayoutApi::class)
@Composable
fun RequestTimeline(events: List<RequestEvent>?, modifier: Modifier = Modifier) {
    val muted = MaterialTheme.colorScheme.onSurfaceVariant
    if (events == null) {
        Text("Loading history…", style = MaterialTheme.typography.bodySmall, color = muted,
            modifier = modifier)
        return
    }
    if (events.isEmpty()) return
    FlowRow(modifier, verticalArrangement = Arrangement.spacedBy(2.dp)) {
        events.forEachIndexed { i, e ->
            Row {
                if (i > 0) {
                    Text("  →  ", style = MaterialTheme.typography.bodySmall, color = muted)
                }
                val bad = e.status == "failed" || e.status == "error"
                Text(
                    eventLabel(e.status),
                    style = MaterialTheme.typography.bodySmall,
                    fontWeight = FontWeight.SemiBold,
                    color = when {
                        e.status == "available" -> ACCENT
                        bad -> MaterialTheme.colorScheme.error
                        else -> MaterialTheme.colorScheme.onSurface
                    },
                )
                Text(" ${formatWhen(e.at)}", style = MaterialTheme.typography.bodySmall, color = muted)
                if (bad && !e.detail.isNullOrBlank()) {
                    Text(" · ${e.detail}", style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.error)
                }
            }
        }
    }
}

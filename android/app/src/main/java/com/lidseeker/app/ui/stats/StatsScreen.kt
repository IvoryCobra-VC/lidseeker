package com.lidseeker.app.ui.stats

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.BarChart
import androidx.compose.material.icons.filled.CloudOff
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import androidx.lifecycle.viewmodel.compose.viewModel
import com.lidseeker.app.data.MonthStat
import com.lidseeker.app.data.Repository
import com.lidseeker.app.data.StatsOut
import com.lidseeker.app.ui.AppCard
import com.lidseeker.app.ui.FullScreenState
import com.lidseeker.app.ui.LoadingState
import com.lidseeker.app.ui.repoFactory
import kotlinx.coroutines.launch
import java.util.Locale
import kotlin.math.max
import kotlin.math.roundToInt

private val AVAILABLE = Color(0xFF22C55E)
private val FAILED = Color(0xFFEF4444)
private val IN_PROGRESS = Color(0xFF6B7280)

class StatsViewModel(private val repo: Repository) : ViewModel() {
    var stats by mutableStateOf<StatsOut?>(null)
        private set
    var loading by mutableStateOf(true)
        private set
    var error by mutableStateOf<String?>(null)
        private set

    fun load() {
        viewModelScope.launch {
            loading = true
            try {
                stats = repo.stats()
                error = null
            } catch (e: Exception) {
                error = e.message ?: "Couldn't load stats"
            } finally {
                loading = false
            }
        }
    }
}

/** 0.4 → "24 min", 5.25 → "5.3 h", 50 → "2.1 days"; null → "—". */
fun formatHours(h: Double?): String = when {
    h == null -> "—"
    h < 1 -> "${max(1, (h * 60).roundToInt())} min"
    h < 48 -> String.format(Locale.US, "%.1f h", h)
    else -> String.format(Locale.US, "%.1f days", h / 24)
}

private val MONTHS = listOf("J", "F", "M", "A", "M", "J", "J", "A", "S", "O", "N", "D")

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun StatsScreen(onBack: () -> Unit) {
    val vm: StatsViewModel = viewModel(factory = repoFactory { StatsViewModel(it) })
    LaunchedEffect(Unit) { vm.load() }

    Scaffold(
        containerColor = MaterialTheme.colorScheme.background,
        topBar = {
            TopAppBar(
                title = { Text("Stats", fontWeight = FontWeight.Bold) },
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
        val s = vm.stats
        val mod = Modifier.fillMaxSize().padding(inner)
        when {
            vm.loading && s == null -> LoadingState(mod)
            s == null -> FullScreenState(
                icon = Icons.Filled.CloudOff,
                title = "Couldn't load stats",
                message = vm.error,
                iconTint = MaterialTheme.colorScheme.error,
                actionLabel = "Try again",
                onAction = { vm.load() },
                modifier = mod,
            )
            (if (s.allTime > 0) s.allTime else s.total) == 0 -> FullScreenState(
                icon = Icons.Filled.BarChart,
                title = "No stats yet",
                message = "Request some music and your history shows up here.",
                modifier = mod,
            )
            else -> StatsContent(s, mod)
        }
    }
}

@Composable
private fun StatsContent(s: StatsOut, modifier: Modifier) {
    Column(
        modifier.verticalScroll(rememberScrollState()).padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            Tile("Requests, all time", (if (s.allTime > 0) s.allTime else s.total).toString(),
                Modifier.weight(1f))
            Tile("Success rate", s.successRate?.let { "${(it * 100).roundToInt()}%" } ?: "—",
                Modifier.weight(1f))
        }
        Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            Tile("Typical time to ready", formatHours(s.medianHoursToAvailable), Modifier.weight(1f))
            Tile("90% ready within", formatHours(s.p90HoursToAvailable), Modifier.weight(1f))
        }
        if (s.byMonth.isNotEmpty()) {
            Panel("Requests per month") {
                Row(horizontalArrangement = Arrangement.spacedBy(14.dp)) {
                    LegendItem(AVAILABLE, "Available")
                    LegendItem(FAILED, "Failed")
                    LegendItem(IN_PROGRESS, "In progress")
                }
                Spacer(Modifier.height(8.dp))
                MonthBars(s.byMonth)
            }
        }
        if (s.failureReasons.isNotEmpty()) {
            Panel("Why requests failed") {
                BarList(s.failureReasons.map { it.reason to it.n })
            }
        }
        if (s.topArtists.isNotEmpty()) {
            Panel("Most requested artists") {
                BarList(s.topArtists.map { it.artist to it.n })
            }
        }
        s.byUser?.takeIf { it.isNotEmpty() }?.let { users ->
            Panel("By user") {
                users.forEach { u ->
                    Row(Modifier.fillMaxWidth().padding(vertical = 4.dp)) {
                        Text(u.username, Modifier.weight(1f), style = MaterialTheme.typography.bodyMedium)
                        Text(
                            "${u.requested} requested · ${u.available} ready · ${u.failed} failed",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun Tile(label: String, value: String, modifier: Modifier = Modifier) {
    AppCard(modifier) {
        Column(Modifier.padding(14.dp)) {
            Text(value, style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold)
            Text(label, style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
    }
}

@Composable
private fun Panel(title: String, content: @Composable () -> Unit) {
    AppCard(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(14.dp)) {
            Text(title, style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)
            Spacer(Modifier.height(8.dp))
            content()
        }
    }
}

@Composable
private fun LegendItem(color: Color, label: String) {
    Row(verticalAlignment = Alignment.CenterVertically) {
        Surface(color = color, shape = RoundedCornerShape(3.dp), modifier = Modifier.size(10.dp)) {}
        Spacer(Modifier.width(5.dp))
        Text(label, style = MaterialTheme.typography.labelSmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant)
    }
}

/** Stacked monthly bars drawn on a Canvas: available / failed / still going. */
@Composable
private fun MonthBars(data: List<MonthStat>) {
    val maxN = max(1, data.maxOf { it.requested })
    val summary = data.joinToString { "${it.month}: ${it.requested}" }
    Column {
        Canvas(
            Modifier
                .fillMaxWidth()
                .height(140.dp)
                .semantics { contentDescription = "Requests per month. $summary" },
        ) {
            val slot = size.width / data.size
            val bw = minOf(22.dp.toPx(), slot - 6.dp.toPx())
            val gap = 2.dp.toPx()
            val r = CornerRadius(4.dp.toPx())
            data.forEachIndexed { i, d ->
                val x = i * slot + (slot - bw) / 2
                val segs = listOf(
                    d.available to AVAILABLE,
                    d.failed to FAILED,
                    max(0, d.requested - d.available - d.failed) to IN_PROGRESS,
                ).filter { it.first > 0 }
                var top = size.height
                segs.forEachIndexed { k, (n, color) ->
                    val h = max(3.dp.toPx(), size.height * n / maxN)
                    val last = k == segs.lastIndex
                    top -= h
                    drawRoundRect(
                        color = color,
                        topLeft = Offset(x, top + if (last) 0f else gap),
                        size = Size(bw, h - if (last) 0f else gap),
                        cornerRadius = if (last) r else CornerRadius.Zero,
                    )
                }
            }
        }
        Row(Modifier.fillMaxWidth()) {
            data.forEach { d ->
                Text(
                    MONTHS.getOrElse((d.month.takeLast(2).toIntOrNull() ?: 1) - 1) { "" },
                    modifier = Modifier.weight(1f),
                    style = MaterialTheme.typography.labelSmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                    textAlign = androidx.compose.ui.text.style.TextAlign.Center,
                )
            }
        }
    }
}

/** Ranked horizontal bars: label · bar · count. */
@Composable
private fun BarList(rows: List<Pair<String, Int>>) {
    val maxN = max(1, rows.maxOf { it.second })
    val track = MaterialTheme.colorScheme.surfaceVariant
    rows.forEach { (label, n) ->
        Row(Modifier.fillMaxWidth().padding(vertical = 4.dp), verticalAlignment = Alignment.CenterVertically) {
            Text(label, Modifier.weight(1.4f), style = MaterialTheme.typography.bodySmall,
                maxLines = 1, overflow = TextOverflow.Ellipsis)
            Spacer(Modifier.width(8.dp))
            Box(Modifier.weight(1f).height(10.dp)) {
                Canvas(Modifier.fillMaxSize()) {
                    drawRoundRect(track, cornerRadius = CornerRadius(3.dp.toPx()))
                    drawRoundRect(
                        AVAILABLE,
                        size = Size(max(3.dp.toPx(), size.width * n / maxN), size.height),
                        cornerRadius = CornerRadius(3.dp.toPx()),
                    )
                }
            }
            Text(n.toString(), Modifier.width(32.dp), style = MaterialTheme.typography.labelMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
                textAlign = androidx.compose.ui.text.style.TextAlign.End)
        }
    }
}

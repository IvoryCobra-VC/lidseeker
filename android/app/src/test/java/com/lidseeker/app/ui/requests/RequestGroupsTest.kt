package com.lidseeker.app.ui.requests

import com.lidseeker.app.data.MusicRequest
import org.junit.Assert.assertEquals
import org.junit.Test
import java.time.ZoneId
import java.time.ZonedDateTime

class RequestGroupsTest {

    private fun req(id: Int, batch: Int? = null, status: String = "pending", ready: Int? = null,
                    total: Int? = null) = MusicRequest(
        id = id, type = "album", foreignId = "f$id", title = "Album $id", status = status,
        createdAt = "2026-11-01T10:00:00+00:00", batchId = batch,
        batchTitle = batch?.let { "Some Artist" }, batchKind = batch?.let { "artist" },
        batchReady = ready, batchTotal = total,
    )

    @Test
    fun `batch rows collapse into one entry where the newest row was`() {
        val rows = listOf(req(5, batch = 1, ready = 1, total = 4), req(4), req(3, batch = 1), req(2))
        val entries = groupRequests(rows)

        assertEquals(listOf("b1", "r4", "r2"), entries.map { it.key })
        val batch = entries[0] as RequestEntry.Batch
        assertEquals("Artist: Some Artist", batch.label)
        assertEquals(listOf(5, 3), batch.items.map { it.id })
        // Server counts (incl. cleared rows) win over what's visible.
        assertEquals(1, batch.ready)
        assertEquals(4, batch.total)
    }

    @Test
    fun `batch counts fall back to visible rows`() {
        val entries = groupRequests(listOf(req(2, batch = 7, status = "available"), req(1, batch = 7)))
        val batch = entries.single() as RequestEntry.Batch
        assertEquals(1, batch.ready)
        assertEquals(2, batch.total)
    }

    @Test
    fun `batch label by kind`() {
        assertEquals("Playlist: Road Trip", batchLabel("playlist", "Road Trip"))
        assertEquals("Batch: Untitled", batchLabel(null, ""))
    }

    @Test
    fun `formatWhen shows time today, date this year, year otherwise`() {
        val utc = ZoneId.of("UTC")
        val now = ZonedDateTime.of(2026, 11, 29, 18, 0, 0, 0, utc)
        assertEquals("14:02", formatWhen("2026-11-29T14:02:10.123456+00:00", utc, now))
        assertEquals("3 Nov 09:05", formatWhen("2026-11-03T09:05:00+00:00", utc, now).replace(".", ""))
        assertEquals("3 Nov 2025", formatWhen("2025-11-03T09:05:00+00:00", utc, now).replace(".", ""))
        assertEquals("", formatWhen("garbage", utc, now))
    }
}

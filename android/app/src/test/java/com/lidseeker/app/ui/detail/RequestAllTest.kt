package com.lidseeker.app.ui.detail

import com.lidseeker.app.data.RequestAllPreview
import kotlinx.serialization.json.Json
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class RequestAllTest {
    @Test
    fun bigBatchNeedsASecondConfirm() {
        assertFalse(needsSecondConfirm(LARGE_BATCH, alreadyConfirmed = false))
        assertTrue(needsSecondConfirm(LARGE_BATCH + 1, alreadyConfirmed = false))
        assertFalse(needsSecondConfirm(LARGE_BATCH + 1, alreadyConfirmed = true))
    }

    @Test
    fun summaryCountsSkips() {
        val p = RequestAllPreview(scope = "studio", total = 17, alreadyInLibrary = 2,
            alreadyRequested = 1, toRequest = 14)
        assertEquals("Request 14 releases (3 already in your library or requested).",
            requestAllSummary(p))
        assertEquals("Request 1 release.", requestAllSummary(p.copy(toRequest = 1,
            alreadyInLibrary = 0, alreadyRequested = 0)))
        assertTrue(requestAllSummary(p.copy(toRequest = 0)).startsWith("Nothing new"))
    }

    @Test
    fun previewParsesServerJson() {
        val json = Json { ignoreUnknownKeys = true }
        val p = json.decodeFromString(RequestAllPreview.serializer(), """
            {"scope":"albums_eps","artist":"X","total":3,"alreadyInLibrary":1,
             "alreadyRequested":0,"toRequest":2,"titles":["A","B"],
             "scopes":{"studio":1,"albums_eps":2,"everything":5}}
        """.trimIndent())
        assertEquals(2, p.toRequest)
        assertEquals(5, p.scopes["everything"])
        assertEquals(listOf("A", "B"), p.titles)
    }
}

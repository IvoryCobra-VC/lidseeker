package com.lidseeker.app.ui

import com.lidseeker.app.data.ActionResult
import com.lidseeker.app.data.Edition
import com.lidseeker.app.data.MusicRequest
import com.lidseeker.app.data.Repository
import com.lidseeker.app.ui.requests.RequestsViewModel
import io.mockk.coEvery
import io.mockk.coVerify
import io.mockk.mockk
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.advanceUntilIdle
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Before
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class EditionChooserTest {

    private val std = Edition(
        key = "14x1", trackCount = 14, representativeReleaseId = "uk-lp", recommended = true,
        label = "14 tracks · CD, Vinyl · 1965", shortLabel = "14-track edition",
        countries = listOf("United Kingdom"), releaseCount = 4,
    )
    private val deluxe = Edition(
        key = "28x2", trackCount = 28, mediumCount = 2, representativeReleaseId = "box",
        label = "28 tracks · 2 discs · CD · 2009", shortLabel = "28-track edition",
    )

    private val dispatcher = StandardTestDispatcher()

    @Before fun setup() { Dispatchers.setMain(dispatcher) }
    @After fun teardown() { Dispatchers.resetMain() }

    @Test
    fun `single edition requests straight away without a prompt`() = runTest {
        var chosen: String? = "unset"
        val c = EditionChooser(this) { listOf(std) }
        c.start("k", "rg", "Rubber Soul") { chosen = it }
        advanceUntilIdle()
        assertNull(c.prompt)
        assertNull(chosen)
    }

    @Test
    fun `failed lookup falls back to the server default`() = runTest {
        var chosen: String? = "unset"
        val c = EditionChooser(this) { throw RuntimeException("offline") }
        c.start("k", "rg", "Rubber Soul") { chosen = it }
        advanceUntilIdle()
        assertNull(c.prompt)
        assertNull(chosen)
    }

    @Test
    fun `several editions prompt with the recommended one preselected`() = runTest {
        var chosen: String? = "unset"
        val c = EditionChooser(this) { listOf(std, deluxe) }
        c.start("k", "rg", "Rubber Soul") { chosen = it }
        advanceUntilIdle()
        val prompt = c.prompt
        assertNotNull(prompt)
        assertEquals("uk-lp", prompt!!.preselected)
        assertEquals("unset", chosen)   // waits for the user

        c.pick("box")
        assertNull(c.prompt)
        assertEquals("box", chosen)
    }

    @Test
    fun `dismiss returns the key and never requests`() = runTest {
        var called = false
        val c = EditionChooser(this) { listOf(std, deluxe) }
        c.start("album-1", "rg", "Rubber Soul") { called = true }
        advanceUntilIdle()
        assertEquals("album-1", c.dismiss())
        assertNull(c.prompt)
        assertEquals(false, called)
    }

    @Test
    fun `prompt preselects the request's current edition`() {
        val p = EditionPrompt("1", "t", listOf(std, deluxe), current = "box")
        assertEquals("box", p.preselected)
        assertEquals("United Kingdom · 4 releases", editionDetail(std))
        assertEquals("1 release", editionDetail(deluxe))
    }

    @Test
    fun `requests change edition goes through the repository`() = runTest {
        val repo: Repository = mockk(relaxed = true)
        val req = MusicRequest(
            id = 5, type = "album", foreignId = "rg", title = "Rubber Soul",
            status = "failed", createdAt = "2026-01-01", releaseForeignId = "box",
        )
        coEvery { repo.albumEditions("rg") } returns listOf(std, deluxe)
        coEvery { repo.changeEdition(5, "uk-lp") } returns ActionResult(true, "Switched")
        coEvery { repo.requests() } returns listOf(req)
        val vm = RequestsViewModel(repo)

        vm.openEditions(req)
        advanceUntilIdle()
        assertEquals("box", vm.editionPrompt?.preselected)

        vm.changeEdition("uk-lp")
        advanceUntilIdle()
        assertNull(vm.editionPrompt)
        assertEquals("Switched", vm.actionMessage)
        coVerify { repo.changeEdition(5, "uk-lp") }
    }
}

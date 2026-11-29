package com.lidseeker.app.ui.importer

import androidx.arch.core.executor.testing.InstantTaskExecutorRule
import com.lidseeker.app.data.ImportAlbum
import com.lidseeker.app.data.ImportConfirmOut
import com.lidseeker.app.data.ImportJob
import com.lidseeker.app.data.ImportProgress
import com.lidseeker.app.data.ImportResult
import com.lidseeker.app.data.Repository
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
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Before
import org.junit.Rule
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class ImportViewModelTest {

    @get:Rule
    val instantTaskRule = InstantTaskExecutorRule()

    private val dispatcher = StandardTestDispatcher()
    private lateinit var repo: Repository

    private val result = ImportResult(
        title = "Road Trip", source = "spotify", totalTracks = 5,
        albums = listOf(
            ImportAlbum(foreignId = "a", title = "A", tracksMatched = 3),
            ImportAlbum(foreignId = "owned", title = "Owned", inLibrary = true),
            ImportAlbum(foreignId = "req", title = "Req", requested = true),
        ),
        unmatched = listOf("x - y"),
    )

    @Before
    fun setup() {
        Dispatchers.setMain(dispatcher)
        repo = mockk(relaxed = true)
    }

    @After
    fun teardown() {
        Dispatchers.resetMain()
    }

    @Test
    fun `start polls until done and ticks only requestable albums`() = runTest {
        coEvery { repo.importPreview("Radiohead - Airbag") } returns
            ImportJob("j1", "running", ImportProgress(0, 5))
        coEvery { repo.importJob("j1") } returnsMany listOf(
            ImportJob("j1", "running", ImportProgress(3, 5)),
            ImportJob("j1", "done", ImportProgress(5, 5), result),
        )
        val vm = ImportViewModel(repo)
        vm.text = "  Radiohead - Airbag "

        vm.start()
        advanceUntilIdle()

        assertEquals("done", vm.job?.state)
        assertEquals(setOf("a"), vm.selected)
        assertFalse(vm.running)
        coVerify(exactly = 2) { repo.importJob("j1") }
    }

    @Test
    fun `toggle ignores locked albums and confirm sends the selection`() = runTest {
        coEvery { repo.importPreview(any()) } returns ImportJob("j2", "done", result = result)
        coEvery { repo.importConfirm("j2", listOf("a")) } returns ImportConfirmOut(7, 1, 0)
        val vm = ImportViewModel(repo)
        vm.text = "x - y"
        vm.start()
        advanceUntilIdle()

        vm.toggle(result.albums[1])          // in library: no-op
        assertEquals(setOf("a"), vm.selected)
        vm.toggle(result.albums[0])
        assertEquals(emptySet<String>(), vm.selected)
        vm.confirm()                         // nothing selected: no call
        advanceUntilIdle()
        coVerify(exactly = 0) { repo.importConfirm(any(), any()) }

        vm.toggle(result.albums[0])
        vm.confirm()
        advanceUntilIdle()
        assertEquals(ImportConfirmOut(7, 1, 0), vm.confirmed)
        assertNull(vm.error)
    }

    @Test
    fun `errors surface and reset clears`() = runTest {
        coEvery { repo.importPreview(any()) } throws RuntimeException("boom")
        val vm = ImportViewModel(repo)
        vm.text = "a - b"
        vm.start()
        advanceUntilIdle()
        assertEquals("boom", vm.error)
        assertNull(vm.job)

        vm.loadFile("x".repeat(300_000))
        assertEquals("That file is too big to import.", vm.error)
        vm.loadFile("Artist - Song")
        assertEquals("Artist - Song", vm.text)
        vm.reset()
        assertNull(vm.error)
    }
}

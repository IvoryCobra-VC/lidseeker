package com.lidseeker.app.ui.detail

import androidx.arch.core.executor.testing.InstantTaskExecutorRule
import com.lidseeker.app.data.Repository
import com.lidseeker.app.data.SearchResult
import io.mockk.coEvery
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
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class ArtistSimilarTest {

    @get:Rule
    val instantTaskRule = InstantTaskExecutorRule()

    private val dispatcher = StandardTestDispatcher()
    private lateinit var repo: Repository

    @Before
    fun setup() {
        Dispatchers.setMain(dispatcher)
        repo = mockk(relaxed = true)
        coEvery { repo.artistAlbums(any()) } returns emptyList()
    }

    @After
    fun teardown() {
        Dispatchers.resetMain()
    }

    @Test
    fun `load fetches similar artists`() = runTest {
        val muse = SearchResult(type = "artist", foreignId = "m", title = "Muse", inLibrary = true)
        coEvery { repo.similarArtists("rh") } returns listOf(muse)
        val vm = ArtistDetailViewModel(repo)

        vm.load("rh")
        advanceUntilIdle()

        assertEquals(listOf(muse), vm.similar)
    }

    @Test
    fun `similar failure is silent and leaves the albums alone`() = runTest {
        coEvery { repo.similarArtists(any()) } throws RuntimeException("ListenBrainz down")
        val vm = ArtistDetailViewModel(repo)

        vm.load("rh")
        advanceUntilIdle()

        assertTrue(vm.similar.isEmpty())
        assertNull(vm.error)
    }
}

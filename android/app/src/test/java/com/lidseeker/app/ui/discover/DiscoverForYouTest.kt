package com.lidseeker.app.ui.discover

import androidx.arch.core.executor.testing.InstantTaskExecutorRule
import com.lidseeker.app.data.Recommendation
import com.lidseeker.app.data.Recommendations
import com.lidseeker.app.data.Repository
import com.lidseeker.app.data.SearchResult
import io.mockk.coEvery
import io.mockk.coVerify
import io.mockk.mockk
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.advanceUntilIdle
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class DiscoverForYouTest {

    @get:Rule
    val instantTaskRule = InstantTaskExecutorRule()

    private val dispatcher = StandardTestDispatcher()
    private lateinit var repo: Repository

    private val portishead = Recommendation(
        artist = SearchResult(type = "artist", foreignId = "p", title = "Portishead"),
        because = listOf("Massive Attack", "Radiohead"),
        score = 4.2,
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
    fun `because line lists the seeds`() {
        assertEquals("Because you have Massive Attack, Radiohead", becauseLine(portishead.because))
        assertNull(becauseLine(emptyList()))
    }

    @Test
    fun `for you loads recommendations`() = runTest {
        coEvery { repo.recommendations() } returns Recommendations(items = listOf(portishead))
        val vm = DiscoverViewModel(repo)

        vm.toggleForYou()
        advanceUntilIdle()

        assertTrue(vm.forYou)
        assertEquals(listOf(portishead), vm.recs?.items)
        assertNull(vm.recsError)
    }

    @Test
    fun `polls while the server is still building`() = runTest {
        coEvery { repo.recommendations() } returnsMany listOf(
            Recommendations(building = true),
            Recommendations(items = listOf(portishead)),
        )
        val vm = DiscoverViewModel(repo)

        vm.toggleForYou()
        runCurrent()
        assertTrue(vm.recs!!.building)

        advanceTimeBy(RECS_POLL_MS + 1)
        runCurrent()
        assertFalse(vm.recs!!.building)
        assertEquals(1, vm.recs!!.items.size)
        coVerify(exactly = 2) { repo.recommendations() }
    }

    @Test
    fun `New chip leaves for you`() = runTest {
        coEvery { repo.recommendations() } returns Recommendations()
        val vm = DiscoverViewModel(repo)
        vm.toggleForYou()
        advanceUntilIdle()

        vm.clearFilters()

        assertFalse(vm.forYou)
    }

    @Test
    fun `failure sets an error`() = runTest {
        coEvery { repo.recommendations() } throws RuntimeException("offline")
        val vm = DiscoverViewModel(repo)

        vm.toggleForYou()
        advanceUntilIdle()

        assertEquals("offline", vm.recsError)
        assertNull(vm.recs)
    }
}

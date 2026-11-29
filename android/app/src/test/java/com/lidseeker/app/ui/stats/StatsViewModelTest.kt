package com.lidseeker.app.ui.stats

import androidx.arch.core.executor.testing.InstantTaskExecutorRule
import com.lidseeker.app.data.MonthStat
import com.lidseeker.app.data.Repository
import com.lidseeker.app.data.StatsOut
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
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Before
import org.junit.Rule
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class StatsViewModelTest {

    @get:Rule
    val instantTaskRule = InstantTaskExecutorRule()

    private val dispatcher = StandardTestDispatcher()
    private lateinit var repo: Repository

    private val stats = StatsOut(
        total = 2, available = 1, pending = 1, downloading = 0, failed = 0, allTime = 10,
        successRate = 0.9, medianHoursToAvailable = 1.5,
        byMonth = listOf(MonthStat("2026-11", 3, 2, 1)),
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
    fun `load fetches stats`() = runTest {
        coEvery { repo.stats() } returns stats
        val vm = StatsViewModel(repo)

        vm.load()
        advanceUntilIdle()

        assertEquals(stats, vm.stats)
        assertNull(vm.error)
        assertFalse(vm.loading)
    }

    @Test
    fun `load failure sets error`() = runTest {
        coEvery { repo.stats() } throws RuntimeException("offline")
        val vm = StatsViewModel(repo)

        vm.load()
        advanceUntilIdle()

        assertNull(vm.stats)
        assertNotNull(vm.error)
        assertFalse(vm.loading)
    }

    @Test
    fun `formatHours picks a readable unit`() {
        assertEquals("—", formatHours(null))
        assertEquals("24 min", formatHours(0.4))
        assertEquals("1 min", formatHours(0.0))
        assertEquals("5.3 h", formatHours(5.25))
        assertEquals("2.1 days", formatHours(50.0))
    }
}

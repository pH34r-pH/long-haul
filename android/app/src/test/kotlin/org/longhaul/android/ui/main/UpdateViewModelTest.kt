package org.longhaul.android.ui.main

import android.content.Intent
import java.io.File
import java.io.IOException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.TestScope
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.longhaul.android.data.InstallEvent
import org.longhaul.android.data.NetworkCall
import org.longhaul.android.data.ReleaseReceipt
import org.longhaul.android.data.ReleaseSource
import org.longhaul.android.data.SignerMismatch
import org.longhaul.android.data.UpdateHost

@OptIn(ExperimentalCoroutinesApi::class)
class UpdateViewModelTest {
    @get:Rule val folder = TemporaryFolder()

    private val dispatcher = StandardTestDispatcher()
    private val release = ReleaseReceipt(10, "0.7.0", 3, "b".repeat(64), "a".repeat(64))
    private var clock = 1_000_000_000L
    private val minute = 60_000L

    private inner class FakeHost : UpdateHost, ReleaseSource {
        var offered: () -> ReleaseReceipt? = { release }
        var checks = 0
        var downloads = 0
        var lastFile: File? = null
        var onDownload: () -> Unit = {}
        var onPrepare: () -> Unit = {}
        var verified = true
        var allowed = true
        var configured = true
        var abandonWorks = true
        var confirmWorks = true
        val committed = mutableListOf<Int>()
        val abandoned = mutableListOf<Int>()
        var cleanUps = 0

        override val installedVersion = 9L
        override val events = MutableSharedFlow<InstallEvent>(extraBufferCapacity = 8)
        override var currentAt: Long? = null
        override var dismissedVersion = 0L
        override fun installedSigner() = "a".repeat(64)
        override fun source() = takeIf { configured }
        override fun canInstall() = allowed
        override fun permissionIntent(): Intent = error("not used")
        override fun downloads(): File = folder.root
        override fun cleanUp() { cleanUps++ }

        override fun current(installedVersion: Long, installedSigner: String, call: NetworkCall): ReleaseReceipt? {
            checks++
            return offered()
        }

        override fun download(receipt: ReleaseReceipt, directory: File, call: NetworkCall, copied: (Long) -> Unit): File {
            downloads++
            val file = File.createTempFile("fixture", ".apk", directory).also { lastFile = it }
            onDownload()
            copied(receipt.sizeBytes)
            return file
        }

        override fun prepare(file: File, release: ReleaseReceipt, copied: (Long) -> Unit): Int? {
            assertTrue(file.exists())
            onPrepare()
            return if (verified) SESSION else null
        }

        override fun commit(session: Int) { committed += session }
        override fun abandon(session: Int): Boolean { abandoned += session; return abandonWorks }
        override fun confirm(session: Int) = confirmWorks
    }

    private val host = FakeHost()

    @Before fun setMain() = Dispatchers.setMain(dispatcher)
    @After fun resetMain() = Dispatchers.resetMain()

    private fun test(body: suspend TestScope.(UpdateViewModel) -> Unit) = runTest(dispatcher) {
        val updates = UpdateViewModel(host, dispatcher) { clock }
        runCurrent()
        body(updates)
    }

    private fun assertNoDownloads() = assertEquals(emptyList<File>(), folder.root.listFiles().orEmpty().toList())

    private fun TestScope.submitted(updates: UpdateViewModel) {
        updates.install(release) { false }
        runCurrent()
        assertEquals(UpdateState.Installing(release), updates.state)
    }

    // Automatic checks

    @Test fun startupCheckAnnouncesAnUpdateWithoutDownloadingIt() = test { updates ->
        updates.onForeground()
        assertEquals("a silent check never shows as checking", UpdateState.Idle, updates.state)
        runCurrent()
        assertEquals(UpdateState.Available(release), updates.state)
        assertTrue(updates.announced)
        assertEquals(0, host.downloads)
    }

    @Test fun automaticCheckIsThrottledWhileCurrent() = test { updates ->
        host.offered = { null }
        repeat(3) { updates.onForeground(); runCurrent() }
        assertEquals(1, host.checks)
        assertEquals(clock, host.currentAt)
        assertFalse(updates.announced)
        clock += 5 * 60 * minute
        updates.onForeground(); runCurrent()
        assertEquals(1, host.checks)
        clock += 60 * minute
        updates.onForeground(); runCurrent()
        assertEquals(2, host.checks)
    }

    @Test fun throttleSurvivesARestart() = test { _ ->
        host.currentAt = clock - minute
        val restarted = UpdateViewModel(host, dispatcher) { clock }
        restarted.onForeground(); runCurrent()
        assertEquals(0, host.checks)
    }

    @Test fun offlineAutomaticCheckIsSilentAndRetriedLater() = test { updates ->
        host.offered = { throw IOException("offline") }
        updates.onForeground(); runCurrent()
        assertEquals(UpdateState.Idle, updates.state)
        updates.onForeground(); runCurrent()
        assertEquals(1, host.checks)
        clock += 15 * minute
        updates.onForeground(); runCurrent()
        assertEquals(2, host.checks)
        assertEquals(UpdateState.Idle, updates.state)
    }

    @Test fun automaticCheckWaitsForAFleetAddress() = test { updates ->
        host.configured = false
        updates.onForeground(); runCurrent()
        assertEquals(UpdateState.Idle, updates.state)
        host.configured = true
        updates.onForeground(); runCurrent()
        assertEquals(1, host.checks)
    }

    @Test fun signerMismatchIsExplainedOnTheCardButNotAnnounced() = test { updates ->
        host.offered = { throw SignerMismatch() }
        updates.onForeground(); runCurrent()
        assertEquals(UpdateState.Failed("The update is signed by a different key than this app."), updates.state)
        assertFalse(updates.announced)
        assertEquals(0, host.downloads)
    }

    @Test fun manualCheckIgnoresTheThrottleAndReportsFailure() = test { updates ->
        host.currentAt = clock
        host.offered = { throw IOException("offline") }
        updates.check()
        assertEquals(UpdateState.Checking, updates.state)
        runCurrent()
        assertEquals(UpdateState.Failed("Couldn’t reach Fleet. Check that Tailscale is on."), updates.state)
    }

    @Test fun dismissedVersionStaysQuietUntilANewerOne() = test { updates ->
        updates.check(); runCurrent()
        updates.dismiss()
        assertFalse(updates.announced)
        assertEquals(UpdateState.Available(release), updates.state)
        assertEquals(10L, host.dismissedVersion)
        host.offered = { release.copy(versionCode = 11) }
        updates.check(); runCurrent()
        assertTrue(updates.announced)
    }

    // Cancellation

    @Test fun cancellingACheckRestoresWhatWasShown() = test { updates ->
        updates.check(); runCurrent()
        updates.check()
        updates.cancel()
        assertEquals(UpdateState.Available(release), updates.state)
        runCurrent()
        assertEquals(UpdateState.Available(release), updates.state)
        assertEquals(1, host.checks)
    }

    @Test fun cancellingADownloadStopsBeforeTheInstallerAndDeletesTheFile() = test { updates ->
        host.onDownload = { updates.cancel() }
        updates.install(release) { false }
        runCurrent()
        assertEquals(UpdateState.Available(release), updates.state)
        assertEquals(1, host.downloads)
        assertEquals(emptyList<Int>(), host.committed)
        assertNoDownloads()
    }

    @Test fun ioErrorCausedByCancellingIsNotReportedAsAFailure() = test { updates ->
        host.onDownload = { updates.cancel(); throw IOException("Socket closed") }
        updates.install(release) { false }
        runCurrent()
        assertEquals(UpdateState.Available(release), updates.state)
    }

    @Test fun cancellingWhileTheSessionIsPreparedAbandonsIt() = test { updates ->
        host.onPrepare = { updates.cancel() }
        updates.install(release) { false }
        runCurrent()
        assertEquals(listOf(SESSION), host.abandoned)
        assertEquals(emptyList<Int>(), host.committed)
        assertNoDownloads()
    }

    @Test fun cancelledDownloadCanBeStartedAgain() = test { updates ->
        host.onDownload = { updates.cancel() }
        updates.install(release) { false }
        runCurrent()
        host.onDownload = {}
        submitted(updates)
        assertEquals(listOf(SESSION), host.committed)
    }

    @Test fun cancellingAHandedOverInstallAbandonsItAndIgnoresItsLateResult() = test { updates ->
        submitted(updates)
        updates.cancel()
        assertEquals(listOf(SESSION), host.abandoned)
        host.events.emit(InstallEvent.Failed(SESSION, "aborted")); runCurrent()
        assertEquals(UpdateState.Available(release), updates.state)
    }

    @Test fun unconfirmedInstallCancellationIsNotClaimedAsDone() = test { updates ->
        submitted(updates)
        host.abandonWorks = false
        updates.cancel()
        assertTrue(updates.state is UpdateState.Failed)
    }

    // Installing

    @Test fun verifiedUpdateIsHandedOverOnceAndItsFileDeleted() = test { updates ->
        updates.install(release) { false }
        updates.install(release) { false }
        runCurrent()
        assertEquals(UpdateState.Installing(release), updates.state)
        assertEquals(listOf(SESSION), host.committed)
        assertEquals(1, host.downloads)
        assertEquals(1, host.cleanUps)
        assertNoDownloads()
    }

    @Test fun busyAppIsNotInterrupted() = test { updates ->
        updates.install(release) { true }
        runCurrent()
        assertEquals(UpdateState.Busy(release), updates.state)
        assertEquals(0, host.downloads)
    }

    @Test fun becomingBusyDuringTheDownloadHoldsTheInstall() = test { updates ->
        var sending = false
        host.onPrepare = { sending = true }
        updates.install(release) { sending }
        runCurrent()
        assertEquals(UpdateState.Busy(release), updates.state)
        assertEquals(emptyList<Int>(), host.committed)
        assertEquals(listOf(SESSION), host.abandoned)
        assertNoDownloads()
    }

    @Test fun missingPermissionIsAskedForBeforeDownloading() = test { updates ->
        host.allowed = false
        updates.install(release) { false }
        runCurrent()
        assertEquals(UpdateState.NeedsPermission(release), updates.state)
        assertEquals(0, host.downloads)
        updates.onForeground(); runCurrent()
        assertEquals(UpdateState.NeedsPermission(release), updates.state)
        host.allowed = true
        updates.onForeground(); runCurrent()
        assertEquals("granting permission does not start the install", UpdateState.Available(release), updates.state)
        assertEquals(0, host.downloads)
    }

    @Test fun archiveThatFailsVerificationIsNeverCommitted() = test { updates ->
        host.verified = false
        updates.install(release) { false }
        runCurrent()
        assertEquals(UpdateState.Failed("The update didn’t pass verification.", release), updates.state)
        assertEquals(emptyList<Int>(), host.committed)
        assertNoDownloads()
    }

    @Test fun installerResultsAreShownForThisSessionOnly() = test { updates ->
        submitted(updates)
        host.events.emit(InstallEvent.Failed(SESSION + 1, "someone else")); runCurrent()
        assertEquals(UpdateState.Installing(release), updates.state)
        host.events.emit(InstallEvent.NeedsConfirmation(SESSION)); runCurrent()
        assertEquals(UpdateState.Confirming(release), updates.state)
        updates.confirm()
        assertEquals(UpdateState.Confirming(release), updates.state)
        host.events.emit(InstallEvent.Failed(SESSION, "Not confirmed")); runCurrent()
        assertEquals(UpdateState.Failed("Not confirmed", release), updates.state)
    }

    @Test fun lostConfirmationCanBeStartedAgain() = test { updates ->
        submitted(updates)
        host.events.emit(InstallEvent.NeedsConfirmation(SESSION)); runCurrent()
        host.confirmWorks = false
        updates.confirm()
        assertEquals(release, (updates.state as UpdateState.Failed).release)
        assertEquals(listOf(SESSION), host.abandoned)
    }

    @Test fun successIsReported() = test { updates ->
        submitted(updates)
        host.events.emit(InstallEvent.Succeeded(SESSION)); runCurrent()
        assertEquals(UpdateState.Installed, updates.state)
    }

    private companion object {
        const val SESSION = 42
    }
}

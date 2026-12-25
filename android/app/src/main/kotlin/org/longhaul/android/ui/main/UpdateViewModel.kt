package org.longhaul.android.ui.main

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewModelScope
import androidx.lifecycle.viewmodel.initializer
import androidx.lifecycle.viewmodel.viewModelFactory
import java.io.File
import java.io.IOException
import kotlin.coroutines.cancellation.CancellationException
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.longhaul.android.data.AndroidUpdateHost
import org.longhaul.android.data.InstallEvent
import org.longhaul.android.data.ReleaseReceipt
import org.longhaul.android.data.ReleaseSource
import org.longhaul.android.data.SignerMismatch
import org.longhaul.android.data.T3HttpError
import org.longhaul.android.data.UpdateHost
import org.longhaul.android.data.autoCheckDue
import org.longhaul.android.data.networkCall

internal sealed interface UpdateState {
    /** The build this state is about, when one is known. */
    val release: ReleaseReceipt? get() = null
    /** Work is under way that the person can cancel. */
    val inFlight: Boolean get() = false

    data object Idle : UpdateState
    data object Checking : UpdateState { override val inFlight get() = true }
    data object Current : UpdateState
    data class Available(override val release: ReleaseReceipt) : UpdateState
    data class Downloading(override val release: ReleaseReceipt) : UpdateState { override val inFlight get() = true }
    /** Handed to Android, which hasn't answered yet. */
    data class Installing(override val release: ReleaseReceipt) : UpdateState { override val inFlight get() = true }
    /** Android wants the person to approve the install. */
    data class Confirming(override val release: ReleaseReceipt) : UpdateState { override val inFlight get() = true }
    data class NeedsPermission(override val release: ReleaseReceipt) : UpdateState
    /** Held because a message was being sent. */
    data class Busy(override val release: ReleaseReceipt) : UpdateState
    data object Installed : UpdateState
    /** Keeps [release] when the same build can simply be tried again. */
    data class Failed(val message: String, override val release: ReleaseReceipt? = null) : UpdateState
}

/** Checks the Fleet release feed and hands a verified APK to Android's installer. One operation runs at a time. */
internal class UpdateViewModel(
    private val host: UpdateHost,
    private val io: CoroutineDispatcher = Dispatchers.IO,
    private val now: () -> Long = System::currentTimeMillis,
) : ViewModel() {
    var state by mutableStateOf<UpdateState>(UpdateState.Idle)
        private set
    /** Bytes of the current download received so far. */
    var downloaded by mutableLongStateOf(0L)
        private set
    private var dismissed by mutableLongStateOf(host.dismissedVersion)

    /** True when the update deserves space outside its own card: something is available or in progress and not put off. */
    val announced: Boolean get() = state.release?.let { state.inFlight || it.versionCode > dismissed } ?: false

    private var work: Job? = null
    private var beforeCheck: UpdateState = UpdateState.Idle
    private var session: Int? = null
    private var attemptedAt: Long? = null
    private val cleanUp = viewModelScope.launch(io) { host.cleanUp() }

    init {
        viewModelScope.launch { host.events.collect(::onInstallEvent) }
    }

    /**
     * Runs whenever the app comes to the front. Looks for an update at most as often as [autoCheckDue] allows, and
     * says nothing when the build is current or Fleet can't be reached.
     */
    fun onForeground() {
        val shown = state
        if (shown is UpdateState.NeedsPermission && host.canInstall()) {
            // Only the prerequisite changed; installing still takes an explicit tap.
            state = UpdateState.Available(shown.release)
            return
        }
        val idle = shown is UpdateState.Idle || shown is UpdateState.Current || shown is UpdateState.Available ||
            (shown is UpdateState.Failed && shown.release == null)
        if (!idle || work?.isActive == true || !autoCheckDue(now(), host.currentAt, attemptedAt)) return
        val source = host.source() ?: return
        val signer = host.installedSigner() ?: return
        attemptedAt = now()
        launchWork {
            try {
                state = lookup(source, signer)
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (mismatch: SignerMismatch) {
                // Not a passing fault: the card explains it, without announcing it elsewhere.
                currentCoroutineContext().ensureActive()
                state = UpdateState.Failed(mismatch.message.orEmpty())
            } catch (_: Exception) {
                currentCoroutineContext().ensureActive()
            }
        }
    }

    fun check() {
        if (state.inFlight) return
        val source = host.source() ?: run { state = UpdateState.Failed(NO_ADDRESS); return }
        val signer = host.installedSigner() ?: run { state = UpdateState.Failed("This build’s signing identity is unavailable."); return }
        beforeCheck = state
        attemptedAt = now()
        state = UpdateState.Checking
        launchWork { reportFailure(null) { state = lookup(source, signer) } }
    }

    private suspend fun lookup(source: ReleaseSource, signer: String): UpdateState {
        val release = networkCall(io) { source.current(host.installedVersion, signer, it) }
        if (release != null) return UpdateState.Available(release)
        host.currentAt = now()
        return UpdateState.Current
    }

    /** [busy] is asked now and again just before the install is handed over, mirroring Wardriver's capture gate. */
    fun install(release: ReleaseReceipt, busy: () -> Boolean) {
        if (state.inFlight) return
        if (busy()) { state = UpdateState.Busy(release); return }
        if (!host.canInstall()) { state = UpdateState.NeedsPermission(release); return }
        val source = host.source() ?: run { state = UpdateState.Failed(NO_ADDRESS, release); return }
        downloaded = 0
        state = UpdateState.Downloading(release)
        launchWork { reportFailure(release) { transfer(source, release, busy) } }
    }

    private suspend fun transfer(source: ReleaseSource, release: ReleaseReceipt, busy: () -> Boolean) {
        var file: File? = null
        var prepared: Int? = null
        try {
            cleanUp.join()
            networkCall(io) { call -> file = source.download(release, host.downloads(), call) { downloaded = it } }
            val apk = checkNotNull(file)
            val caller = currentCoroutineContext()
            withContext(io) { prepared = host.prepare(apk, release) { caller.ensureActive() } }
            val id = checkNotNull(prepared) { "The update didn’t pass verification." }
            // Nothing suspends between this question and the commit, so a message can't start sending in between.
            if (busy()) { state = UpdateState.Busy(release); return }
            host.commit(id)
            prepared = null
            session = id
            state = UpdateState.Installing(release)
        } finally {
            withContext(NonCancellable + io) {
                prepared?.let(host::abandon)
                file?.delete()
            }
        }
    }

    /** Stops whatever is under way and returns to where the person was. */
    fun cancel() {
        when (val current = state) {
            UpdateState.Checking -> { work?.cancel(); state = beforeCheck }
            is UpdateState.Downloading -> { work?.cancel(); state = UpdateState.Available(current.release) }
            is UpdateState.Installing -> cancelSession(current.release)
            is UpdateState.Confirming -> cancelSession(current.release)
            else -> Unit
        }
    }

    private fun cancelSession(release: ReleaseReceipt) {
        val id = session
        session = null
        state = if (id != null && host.abandon(id)) UpdateState.Available(release)
            else UpdateState.Failed("Android couldn’t confirm the update was cancelled. It may still install.", release)
    }

    /** Reopens Android's confirmation if it was missed. */
    fun confirm() {
        val waiting = state as? UpdateState.Confirming ?: return
        val id = session
        if (id != null && host.confirm(id)) return
        id?.let(host::abandon)
        session = null
        state = UpdateState.Failed("Android’s confirmation is no longer available. Start the update again.", waiting.release)
    }

    /** Puts this version off. It stays on the This phone tab, and a newer one is announced again. */
    fun dismiss() {
        val release = state.release ?: return
        dismissed = release.versionCode
        host.dismissedVersion = release.versionCode
    }

    fun permissionIntent() = host.permissionIntent()

    private fun onInstallEvent(event: InstallEvent) {
        // A session this screen already gave up on can still report back; only success is news then.
        if (event is InstallEvent.Succeeded) { session = null; state = UpdateState.Installed; return }
        val release = state.release
        if (event.session != session || release == null) return
        when (event) {
            is InstallEvent.NeedsConfirmation -> state = UpdateState.Confirming(release)
            is InstallEvent.Failed -> { session = null; state = UpdateState.Failed(event.message, release) }
            is InstallEvent.Succeeded -> Unit
        }
    }

    /** Replaces any earlier job, letting it finish cleaning up before the next one starts. */
    private fun launchWork(block: suspend () -> Unit) {
        val previous = work
        previous?.cancel()
        work = viewModelScope.launch {
            previous?.join()
            block()
        }
    }

    private suspend fun reportFailure(release: ReleaseReceipt?, block: suspend () -> Unit) {
        try {
            block()
        } catch (cancel: CancellationException) {
            throw cancel
        } catch (failure: Exception) {
            // Closing the connection to cancel also surfaces as an I/O error; that isn't a failure to report.
            currentCoroutineContext().ensureActive()
            state = UpdateState.Failed(message(failure, downloading = release != null), release)
        }
    }

    private fun message(failure: Exception, downloading: Boolean) = when {
        failure is SignerMismatch -> failure.message.orEmpty()
        failure is T3HttpError && failure.status == 404 ->
            if (downloading) "Fleet no longer has that version. Check for updates again." else "No release has been published yet."
        failure is T3HttpError && failure.status in listOf(401, 403) -> "Fleet declined this phone. Is Tailscale on?"
        failure is IOException -> failure.message?.takeIf { it.startsWith("The ") } ?: "Couldn’t reach Fleet. Check that Tailscale is on."
        else -> failure.message ?: "The update check failed."
    }

    companion object {
        private const val NO_ADDRESS = "Set the Fleet address on the Fleet tab first."

        val Factory: ViewModelProvider.Factory = viewModelFactory {
            initializer { UpdateViewModel(AndroidUpdateHost(checkNotNull(this[ViewModelProvider.AndroidViewModelFactory.APPLICATION_KEY]))) }
        }
    }
}

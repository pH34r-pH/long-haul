package org.longhaul.android.ui.main

import android.app.Application
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import java.io.IOException
import kotlin.coroutines.cancellation.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.filterNotNull
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.longhaul.android.BuildConfig
import org.longhaul.android.data.ApkArchive
import org.longhaul.android.data.ReleaseFeed
import org.longhaul.android.data.ReleaseReceipt
import org.longhaul.android.data.SignerMismatch
import org.longhaul.android.data.T3HttpError
import org.longhaul.android.data.UpdateEvents
import org.longhaul.android.data.UpdateInstaller
import org.longhaul.android.data.fleetEndpoint

internal sealed interface UpdateState {
    data object Idle : UpdateState
    data object Checking : UpdateState
    data object Current : UpdateState
    data class Available(val release: ReleaseReceipt) : UpdateState
    data object Downloading : UpdateState
    data object Installing : UpdateState
    data class NeedsPermission(val release: ReleaseReceipt) : UpdateState
    data class Failed(val message: String) : UpdateState
}

/** Checks the Fleet release feed and hands a verified APK to Android's installer. */
internal class UpdateViewModel(private val app: Application) : AndroidViewModel(app) {
    private val prefs = app.getSharedPreferences("long-haul", 0)
    var state by mutableStateOf<UpdateState>(UpdateState.Idle)
        private set

    init {
        viewModelScope.launch {
            UpdateEvents.failure.filterNotNull().collect { state = UpdateState.Failed(it); UpdateEvents.failure.value = null }
        }
    }

    private fun feed(): ReleaseFeed? =
        runCatching { ReleaseFeed(fleetEndpoint(prefs.getString("fleet-url", "").orEmpty(), BuildConfig.DEBUG)) }.getOrNull()

    fun check() {
        if (state is UpdateState.Checking || state is UpdateState.Downloading) return
        val feed = feed() ?: run { state = UpdateState.Failed("Set the Fleet address on the Fleet tab first."); return }
        val signer = ApkArchive.installedSigner(app)
            ?: run { state = UpdateState.Failed("This build’s signing identity is unavailable."); return }
        state = UpdateState.Checking
        viewModelScope.launch { state = lookup(feed, signer) }
    }

    private suspend fun lookup(feed: ReleaseFeed, signer: String): UpdateState = try {
        val release = withContext(Dispatchers.IO) { feed.current(BuildConfig.VERSION_CODE.toLong(), signer) }
        if (release == null) UpdateState.Current else UpdateState.Available(release)
    } catch (cancel: CancellationException) {
        throw cancel
    } catch (failure: Exception) {
        UpdateState.Failed(message(failure))
    }

    /** [busy] gates installation while the app is mid-submit, mirroring Wardriver's capture gate. */
    fun install(release: ReleaseReceipt, busy: Boolean) {
        if (busy) { state = UpdateState.Failed("Finish what you’re sending first, then update."); return }
        if (!UpdateInstaller.canInstall(app)) { state = UpdateState.NeedsPermission(release); return }
        val feed = feed() ?: return
        state = UpdateState.Downloading
        viewModelScope.launch {
            state = try {
                withContext(Dispatchers.IO) {
                    val file = feed.download(release, app.cacheDir)
                    try {
                        check(UpdateInstaller.submit(app, file, release, BuildConfig.VERSION_CODE.toLong())) {
                            "The update didn’t pass verification."
                        }
                    } finally {
                        file.delete()
                    }
                }
                UpdateState.Installing
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (failure: Exception) {
                UpdateState.Failed(message(failure))
            }
        }
    }

    fun permissionIntent() = UpdateInstaller.permissionIntent(app)

    private fun message(failure: Exception) = when {
        failure is SignerMismatch -> failure.message.orEmpty()
        failure is T3HttpError && failure.status == 404 -> "No release has been published yet."
        failure is T3HttpError && failure.status in listOf(401, 403) -> "Fleet declined this phone. Is Tailscale on?"
        failure is IOException -> failure.message?.takeIf { it.startsWith("The ") } ?: "Couldn’t reach Fleet. Check that Tailscale is on."
        else -> failure.message ?: "The update check failed."
    }
}

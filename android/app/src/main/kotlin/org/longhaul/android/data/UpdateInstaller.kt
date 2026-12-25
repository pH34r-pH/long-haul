package org.longhaul.android.data

import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.net.Uri
import android.os.Build
import android.provider.Settings
import java.io.File
import kotlinx.coroutines.flow.MutableStateFlow

/** What Android reports about one installer session after the app has handed it over. */
internal sealed interface InstallEvent {
    val session: Int

    data class NeedsConfirmation(override val session: Int) : InstallEvent
    data class Succeeded(override val session: Int) : InstallEvent
    data class Failed(override val session: Int, val message: String) : InstallEvent
}

internal object UpdateEvents {
    val latest = MutableStateFlow<InstallEvent?>(null)
}

/** Says what went wrong in plain words; Android's own detail is kept only for causes it alone can explain. */
internal fun installFailure(status: Int, detail: String?): String = when (status) {
    PackageInstaller.STATUS_FAILURE_ABORTED -> "The update wasn’t confirmed, so nothing changed."
    PackageInstaller.STATUS_FAILURE_BLOCKED -> "Android or a device policy blocked the update."
    PackageInstaller.STATUS_FAILURE_CONFLICT -> "The update conflicts with the installed app. Its signing key may differ."
    PackageInstaller.STATUS_FAILURE_INCOMPATIBLE -> "This update doesn’t support this phone."
    PackageInstaller.STATUS_FAILURE_INVALID -> "Android rejected the update file."
    PackageInstaller.STATUS_FAILURE_STORAGE -> "There isn’t enough free storage to install the update."
    else -> detail?.takeIf { it.isNotBlank() }?.take(200) ?: "Android couldn’t install the update (code $status)."
}

internal object UpdateInstaller {
    const val ACTION = "org.longhaul.android.UPDATE_RESULT"
    @Volatile private var confirmation: Pair<Int, Intent>? = null

    fun canInstall(context: Context) = context.packageManager.canRequestPackageInstalls()

    fun permissionIntent(context: Context) =
        Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${context.packageName}"))

    /**
     * Re-verifies the file and copies it into a new installer session, checking the bytes again on the way in.
     * Returns null when verification fails. The caller must [commit] or [abandon] the session it gets.
     * [copied] may throw to stop the copy, which abandons the session.
     */
    fun prepare(context: Context, file: File, receipt: ReleaseReceipt, currentVersion: Long, copied: (Long) -> Unit): Int? {
        if (!canInstall(context) || receipt.versionCode <= currentVersion || file.length() != receipt.sizeBytes ||
            !ApkArchive.matches(context, file, receipt)) return null
        val installer = context.packageManager.packageInstaller
        val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL).apply {
            setAppPackageName(context.packageName)
            setSize(receipt.sizeBytes)
            if (Build.VERSION.SDK_INT >= 31) setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED)
        }
        val id = installer.createSession(params)
        var ready = false
        try {
            installer.openSession(id).use { session ->
                file.inputStream().use { input ->
                    session.openWrite("base.apk", 0, receipt.sizeBytes).use { output ->
                        check(copyAndVerify(input, output, receipt, copied)) { "The update changed while installing." }
                        session.fsync(output)
                    }
                }
            }
            ready = true
            return id
        } finally {
            if (!ready) abandon(context, id)
        }
    }

    fun commit(context: Context, id: Int) {
        context.packageManager.packageInstaller.openSession(id).use { it.commit(callback(context, id).intentSender) }
    }

    /** False when Android can't confirm that the session is gone. */
    fun abandon(context: Context, id: Int): Boolean {
        if (confirmation?.first == id) confirmation = null
        return runCatching { context.packageManager.packageInstaller.abandonSession(id) }.isSuccess
    }

    /** Clears sessions a previous run of the app left behind. */
    fun abandonLeftovers(context: Context) {
        val sessions = runCatching { context.packageManager.packageInstaller.mySessions }.getOrDefault(emptyList())
        for (session in sessions) abandon(context, session.sessionId)
    }

    fun awaitConfirmation(id: Int, intent: Intent) {
        confirmation = id to intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
    }

    /** Opens Android's own confirmation for the session; false when it is no longer available. */
    fun confirm(context: Context, id: Int): Boolean {
        val intent = confirmation?.takeIf { it.first == id }?.second ?: return false
        return runCatching { context.startActivity(intent) }.isSuccess
    }

    private fun callback(context: Context, id: Int): PendingIntent {
        val intent = Intent(ACTION).setComponent(ComponentName(context, UpdateResultReceiver::class.java))
        // The installer must be able to add its status extras, so the intent has to be mutable; it is explicit to this app.
        return PendingIntent.getBroadcast(context, id, intent, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_MUTABLE)
    }
}

class UpdateResultReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != UpdateInstaller.ACTION) return
        val id = intent.getIntExtra(PackageInstaller.EXTRA_SESSION_ID, -1)
        val status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)
        UpdateEvents.latest.value = when (status) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> askToConfirm(context, id, intent)
            PackageInstaller.STATUS_SUCCESS -> InstallEvent.Succeeded(id)
            else -> InstallEvent.Failed(id, installFailure(status, intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE)))
        }
    }

    @Suppress("DEPRECATION")
    private fun askToConfirm(context: Context, id: Int, intent: Intent): InstallEvent {
        val confirm: Intent? = if (Build.VERSION.SDK_INT >= 33) intent.getParcelableExtra(Intent.EXTRA_INTENT, Intent::class.java)
            else intent.getParcelableExtra<Intent>(Intent.EXTRA_INTENT)
        if (confirm == null) {
            UpdateInstaller.abandon(context, id)
            return InstallEvent.Failed(id, "Android didn’t offer a way to confirm the update.")
        }
        UpdateInstaller.awaitConfirmation(id, confirm)
        // Android ignores this when the app is in the background; the Confirm button covers that case.
        UpdateInstaller.confirm(context, id)
        return InstallEvent.NeedsConfirmation(id)
    }
}

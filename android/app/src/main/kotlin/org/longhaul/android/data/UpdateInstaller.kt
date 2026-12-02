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

/** Installer outcomes that arrive after the app has handed a session to Android. */
internal object UpdateEvents {
    val failure = MutableStateFlow<String?>(null)
}

internal object UpdateInstaller {
    private const val ACTION = "org.longhaul.android.UPDATE_RESULT"

    fun canInstall(context: Context) = context.packageManager.canRequestPackageInstalls()

    fun permissionIntent(context: Context) =
        Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${context.packageName}"))

    /** Re-verifies the file, writes it into an installer session, and commits. Returns false if nothing was committed. */
    fun submit(context: Context, file: File, receipt: ReleaseReceipt, currentVersion: Long): Boolean {
        if (!canInstall(context) || receipt.versionCode <= currentVersion || file.length() != receipt.sizeBytes ||
            !ApkArchive.matches(context, file, receipt)) return false
        val installer = context.packageManager.packageInstaller
        val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL).apply {
            setAppPackageName(context.packageName)
            setSize(receipt.sizeBytes)
            if (Build.VERSION.SDK_INT >= 31) setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED)
        }
        val id = installer.createSession(params)
        var committed = false
        try {
            installer.openSession(id).use { session ->
                file.inputStream().use { input ->
                    session.openWrite("base.apk", 0, receipt.sizeBytes).use { output ->
                        check(copyAndVerify(input, output, receipt)) { "The update changed while installing." }
                        session.fsync(output)
                    }
                }
                session.commit(callback(context, id).intentSender)
                committed = true
            }
            return true
        } finally {
            if (!committed) runCatching { installer.abandonSession(id) }
        }
    }

    private fun callback(context: Context, id: Int): PendingIntent {
        val intent = Intent(ACTION).setComponent(ComponentName(context, UpdateResultReceiver::class.java))
        // The installer must be able to add its status extras, so the intent has to be mutable; it is explicit to this app.
        return PendingIntent.getBroadcast(context, id, intent, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_MUTABLE)
    }
}

class UpdateResultReceiver : BroadcastReceiver() {
    @Suppress("DEPRECATION")
    override fun onReceive(context: Context, intent: Intent) {
        when (val status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                val confirm = if (Build.VERSION.SDK_INT >= 33) intent.getParcelableExtra(Intent.EXTRA_INTENT, Intent::class.java)
                    else intent.getParcelableExtra(Intent.EXTRA_INTENT)
                confirm?.let { context.startActivity(it.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) }
            }
            PackageInstaller.STATUS_SUCCESS -> Unit
            else -> UpdateEvents.failure.value = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE)
                ?.takeIf { it.isNotBlank() } ?: "Android couldn’t install the update (code $status)."
        }
    }
}

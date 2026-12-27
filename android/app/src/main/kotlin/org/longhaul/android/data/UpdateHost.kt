package org.longhaul.android.data

import android.content.Context
import android.content.Intent
import java.io.File
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.filterNotNull
import org.longhaul.android.BuildConfig

/** Everything the update flow needs from the phone, so the flow itself can be tested without one. */
internal interface UpdateHost {
    val installedVersion: Long
    val events: Flow<InstallEvent>
    /** When a check last found this build current. */
    var currentAt: Long?
    /** The newest version the person chose to put off. */
    var dismissedVersion: Long

    fun installedSigner(): String?
    /** Null until a valid Fleet address is saved. */
    fun source(): ReleaseSource?
    fun canInstall(): Boolean
    fun permissionIntent(): Intent
    fun downloads(): File
    /** Removes downloads and installer sessions that an interrupted run left behind. */
    fun cleanUp()

    fun prepare(file: File, release: ReleaseReceipt, copied: (Long) -> Unit): Int?
    fun commit(session: Int)
    fun abandon(session: Int): Boolean
    fun confirm(session: Int): Boolean
}

internal class AndroidUpdateHost(private val app: Context) : UpdateHost {
    private val prefs = app.getSharedPreferences("long-haul", 0)

    override val installedVersion = BuildConfig.VERSION_CODE.toLong()
    override val events = UpdateEvents.latest.filterNotNull()

    override var currentAt: Long?
        get() = prefs.getLong("update-current-at", 0).takeIf { it > 0 }
        set(value) = prefs.edit().putLong("update-current-at", value ?: 0).apply()

    override var dismissedVersion: Long
        get() = prefs.getLong("update-dismissed", 0)
        set(value) = prefs.edit().putLong("update-dismissed", value).apply()

    override fun installedSigner() = ApkArchive.installedSigner(app)

    override fun source(): ReleaseSource? =
        runCatching { ReleaseFeed(fleetEndpoint(prefs.getString("fleet-url", "").orEmpty(), BuildConfig.DEBUG)) }.getOrNull()

    override fun canInstall() = UpdateInstaller.canInstall(app)
    override fun permissionIntent() = UpdateInstaller.permissionIntent(app)
    override fun downloads() = File(app.cacheDir, "updates").apply { mkdirs() }

    override fun cleanUp() {
        UpdateInstaller.abandonLeftovers(app)
        downloads().listFiles()?.forEach(File::delete)
        // Builds up to 0.6.0 downloaded straight into the cache directory.
        app.cacheDir.listFiles { file -> file.name.startsWith("long-haul-update-") }?.forEach(File::delete)
    }

    override fun prepare(file: File, release: ReleaseReceipt, copied: (Long) -> Unit) =
        UpdateInstaller.prepare(app, file, release, installedVersion, copied)

    override fun commit(session: Int) = UpdateInstaller.commit(app, session)
    override fun abandon(session: Int) = UpdateInstaller.abandon(app, session)
    override fun confirm(session: Int) = UpdateInstaller.confirm(app, session)
}

package org.longhaul.android.data

import android.content.Context
import android.content.pm.PackageInfo
import android.content.pm.PackageManager
import android.os.Build
import java.io.File
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.HttpURLConnection
import java.net.URI
import java.security.MessageDigest
import org.json.JSONObject

internal class SignerMismatch : IllegalArgumentException("The update is signed by a different key than this app.")

/** A validated artifact identity, not an installation authorization. */
internal data class ReleaseReceipt(
    val versionCode: Long, val versionName: String, val sizeBytes: Long, val sha256: String, val signerSha256: String,
)

private val SHA = Regex("[a-f0-9]{64}")
private const val PACKAGE_ID = "org.longhaul.android"
private const val KIND = "long-haul-android-release"
private const val MAX_APK = 512L * 1024 * 1024
private const val MAX_VERSION = 2_100_000_000L

/**
 * Returns the receipt when it describes a newer build signed by [installedSigner], null when the
 * installed build is already current. Throws [SignerMismatch] before any download is attempted.
 */
internal fun parseReceipt(root: JSONObject, installedVersion: Long, installedSigner: String): ReleaseReceipt? {
    require(SHA.matches(installedSigner)) { "This build’s signing identity is unavailable." }
    require(root.optInt("schemaVersion") == 1 && root.optString("kind") == KIND && root.optString("packageId") == PACKAGE_ID) {
        "The update feed isn’t for this app."
    }
    if (root.optString("signerSha256") != installedSigner) throw SignerMismatch()
    val version = root.optLong("versionCode")
    require(version in 1..MAX_VERSION) { "The update feed has an invalid version." }
    val apk = root.getJSONObject("apk")
    val size = apk.optLong("sizeBytes")
    val hash = apk.optString("sha256")
    require(apk.optString("fileName") == "long-haul-$version.apk" && size in 1..MAX_APK && SHA.matches(hash)) {
        "The update feed has an invalid file description."
    }
    if (version <= installedVersion) return null
    return ReleaseReceipt(version, root.optString("versionName"), size, hash, installedSigner)
}

/** Copies at most the promised size and confirms its SHA-256; the caller deletes the output on any failure. */
internal fun copyAndVerify(input: InputStream, output: OutputStream, receipt: ReleaseReceipt): Boolean {
    val digest = MessageDigest.getInstance("SHA-256")
    val buffer = ByteArray(64 * 1024)
    var total = 0L
    while (true) {
        val read = input.read(buffer)
        if (read < 0) break
        total += read
        if (read == 0 || total > receipt.sizeBytes) return false
        digest.update(buffer, 0, read)
        output.write(buffer, 0, read)
    }
    val actual = digest.digest().joinToString("") { "%02x".format(it.toInt() and 0xff) }
    return total == receipt.sizeBytes && MessageDigest.isEqual(actual.toByteArray(), receipt.sha256.toByteArray())
}

@Suppress("DEPRECATION")
internal object ApkArchive {
    private val flags get() = if (Build.VERSION.SDK_INT >= 28) PackageManager.GET_SIGNING_CERTIFICATES else PackageManager.GET_SIGNATURES

    private fun signer(info: PackageInfo): String? {
        val signatures = if (Build.VERSION.SDK_INT >= 28) info.signingInfo?.apkContentsSigners else info.signatures
        if (signatures == null || signatures.size != 1) return null
        return MessageDigest.getInstance("SHA-256").digest(signatures.single().toByteArray())
            .joinToString("") { "%02x".format(it.toInt() and 0xff) }
    }

    fun installedSigner(context: Context): String? =
        runCatching { signer(context.packageManager.getPackageInfo(context.packageName, flags)) }.getOrNull()

    /** The downloaded file must be this app, at the promised version, signed by the key that signed this install. */
    fun matches(context: Context, file: File, receipt: ReleaseReceipt): Boolean = runCatching {
        val info = context.packageManager.getPackageArchiveInfo(file.absolutePath, flags) ?: return false
        val version = if (Build.VERSION.SDK_INT >= 28) info.longVersionCode else info.versionCode.toLong()
        info.packageName == context.packageName && version == receipt.versionCode &&
            signer(info) == receipt.signerSha256 && installedSigner(context) == receipt.signerSha256
    }.getOrDefault(false)
}

/** Reads the release feed from the Fleet service; tailnet identity is the only credential. */
internal class ReleaseFeed(private val base: URI, private val http: T3Http = T3Http()) {
    fun current(installedVersion: Long, installedSigner: String): ReleaseReceipt? {
        val body = http.request(base.resolve("/v1/releases/android/current")) { _, reader ->
            requireNotNull(reader).readBounded()
        }
        return parseReceipt(JSONObject(body), installedVersion, installedSigner)
    }

    /** Downloads into [directory]; any failure removes the partial file. */
    fun download(receipt: ReleaseReceipt, directory: File): File {
        val file = File.createTempFile("long-haul-update-", ".apk", directory)
        var done = false
        val connection = base.resolve("/v1/releases/android/apk/${receipt.versionCode}").toURL().openConnection() as HttpURLConnection
        try {
            connection.instanceFollowRedirects = false
            connection.connectTimeout = 12_000
            connection.readTimeout = 30_000
            if (connection.responseCode != 200) throw T3HttpError(connection.responseCode)
            require(connection.contentLengthLong in listOf(-1L, receipt.sizeBytes)) { "The update isn’t the size Fleet promised." }
            val ok = connection.inputStream.use { input -> file.outputStream().use { copyAndVerify(input, it, receipt) } }
            if (!ok) throw IOException("The downloaded update didn’t match its checksum.")
            done = true
            return file
        } finally {
            connection.disconnect()
            if (!done) file.delete()
        }
    }
}

package org.longhaul.android.data

import android.content.pm.PackageInstaller
import com.sun.net.httpserver.HttpServer
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.net.InetSocketAddress
import java.net.URI
import java.security.MessageDigest
import kotlin.coroutines.cancellation.CancellationException
import org.json.JSONObject
import org.longhaul.android.BuildConfig
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class UpdatesTest {
    @get:Rule val folder = TemporaryFolder()

    private val signer = "a".repeat(64)
    private val bytes = "apk".toByteArray()
    private val sha = MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it.toInt() and 0xff) }

    private fun receipt(version: Int = 7, signerSha: String = signer, size: Int = bytes.size, name: String = "long-haul-$version.apk") = JSONObject(
        """{"schemaVersion":1,"kind":"long-haul-android-release","packageId":"org.longhaul.android","versionCode":$version,
        "versionName":"0.$version","signerSha256":"$signerSha","apk":{"fileName":"$name","sizeBytes":$size,"sha256":"$sha"}}""",
    )

    private fun apk(root: JSONObject, key: String, value: Any) = root.apply { getJSONObject("apk").put(key, value) }

    private fun assertRefused(root: JSONObject) {
        assertThrows(IllegalArgumentException::class.java) { parseReceipt(root, 1, signer) }
    }

    @Test fun newerReleaseFromTheSameSignerIsOffered() {
        assertEquals(7L, parseReceipt(receipt(), installedVersion = 6, installedSigner = signer)?.versionCode)
    }

    @Test fun currentBuildUpgradesThePublished060ReleaseExactlyOnce() {
        val advertised = receipt(version = BuildConfig.VERSION_CODE).put("versionName", BuildConfig.VERSION_NAME)
        val offered = parseReceipt(advertised, installedVersion = 9, installedSigner = signer)
        assertEquals(BuildConfig.VERSION_CODE.toLong(), offered?.versionCode)
        assertEquals(BuildConfig.VERSION_NAME, offered?.versionName)
        assertNull(parseReceipt(advertised, installedVersion = BuildConfig.VERSION_CODE.toLong(), installedSigner = signer))
    }

    @Test fun currentOrOlderReleaseIsNotOffered() {
        assertNull(parseReceipt(receipt(), installedVersion = 7, installedSigner = signer))
        assertNull(parseReceipt(receipt(), installedVersion = 9, installedSigner = signer))
    }

    @Test fun differentSignerIsRejectedBeforeAnyDownload() {
        assertThrows(SignerMismatch::class.java) { parseReceipt(receipt(signerSha = "b".repeat(64)), 1, signer) }
        assertThrows(SignerMismatch::class.java) { parseReceipt(receipt(signerSha = ""), 1, signer) }
    }

    @Test fun anUnreadableInstalledSignerNeverMatches() {
        assertThrows(IllegalArgumentException::class.java) { parseReceipt(receipt(signerSha = ""), 1, "") }
    }

    @Test fun malformedReceiptsAreRejected() {
        assertRefused(receipt(name = "../evil.apk"))
        assertRefused(receipt(size = 0))
        assertRefused(receipt(version = 0))
        assertRefused(JSONObject(receipt().toString()).apply { remove("apk") })
    }

    @Test fun receiptsForAnotherAppOrFormatAreRejected() {
        assertRefused(receipt().put("packageId", "org.longhaul.other"))
        assertRefused(receipt().put("kind", "wardriver-vnext-development-release"))
        assertRefused(receipt().put("schemaVersion", 2))
    }

    @Test fun numbersMustBeIntegersWithinBounds() {
        assertRefused(receipt().put("versionCode", "7"))
        assertRefused(receipt().put("versionCode", 7.5))
        assertRefused(receipt().put("versionCode", 2_100_000_001L).also { apk(it, "fileName", "long-haul-2100000001.apk") })
        assertRefused(apk(receipt(), "sizeBytes", 512L * 1024 * 1024 + 1))
        assertRefused(apk(receipt(), "sizeBytes", "3"))
    }

    @Test fun checksumMustBeSixtyFourLowercaseHexDigits() {
        for (bad in listOf("", "a".repeat(63), "a".repeat(65), "g".repeat(64), "A".repeat(64))) assertRefused(apk(receipt(), "sha256", bad))
    }

    @Test fun versionNamesAreBounded() {
        assertRefused(receipt().put("versionName", "9".repeat(65)))
        assertRefused(receipt().put("versionName", "1.0\nInstall now"))
        assertEquals("build 7", parseReceipt(receipt().put("versionName", ""), 1, signer)?.versionName)
    }

    @Test fun downloadMustMatchSizeAndChecksum() {
        val release = parseReceipt(receipt(), 1, signer)!!
        val ok = ByteArrayOutputStream()
        assertTrue(copyAndVerify(ByteArrayInputStream(bytes), ok, release))
        assertArrayEquals(bytes, ok.toByteArray())
        assertFalse(copyAndVerify(ByteArrayInputStream("apX".toByteArray()), ByteArrayOutputStream(), release))
        assertFalse(copyAndVerify(ByteArrayInputStream(bytes + 1), ByteArrayOutputStream(), release))
        assertFalse(copyAndVerify(ByteArrayInputStream(bytes.copyOf(2)), ByteArrayOutputStream(), release))
    }

    @Test fun oversizedDownloadStopsBeforeWritingPastThePromise() {
        val release = parseReceipt(receipt(), 1, signer)!!
        val output = ByteArrayOutputStream()
        assertFalse(copyAndVerify(ByteArrayInputStream(ByteArray(1024 * 1024)), output, release))
        assertEquals(0, output.size())
    }

    // Automatic checks

    private val minute = 60_000L
    private val start = 1_000_000_000L

    @Test fun automaticCheckRunsTheFirstTimeAndThenWaits() {
        assertTrue(autoCheckDue(start, currentAt = null, attemptedAt = null))
        assertFalse(autoCheckDue(start + 5 * 60 * minute, currentAt = start, attemptedAt = null))
        assertTrue(autoCheckDue(start + 6 * 60 * minute, currentAt = start, attemptedAt = null))
    }

    @Test fun anAttemptThatLearnedNothingIsRetriedSooner() {
        assertFalse(autoCheckDue(start + 14 * minute, currentAt = null, attemptedAt = start))
        assertTrue(autoCheckDue(start + 15 * minute, currentAt = null, attemptedAt = start))
    }

    @Test fun aClockSetBackDoesNotBlockChecks() {
        assertTrue(autoCheckDue(start, currentAt = start + 60 * minute, attemptedAt = null))
    }

    // The feed over HTTP

    private fun serving(current: String = receipt().toString(), apk: ByteArray = bytes, test: (ReleaseFeed) -> Unit) {
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        for ((path, body) in listOf("/v1/releases/android/current" to current.toByteArray(), "/v1/releases/android/apk/7" to apk)) {
            server.createContext(path) { request ->
                request.sendResponseHeaders(200, body.size.toLong())
                runCatching { request.responseBody.use { it.write(body) } }
            }
        }
        server.start()
        try {
            test(ReleaseFeed(URI("http://127.0.0.1:${server.address.port}/v1/fleet")))
        } finally {
            server.stop(0)
        }
    }

    private fun leftovers() = folder.root.listFiles().orEmpty().toList()

    @Test fun verifiedDownloadIsKeptAndItsProgressReported() = serving { feed ->
        val release = feed.current(6, signer, NetworkCall())!!
        val progress = mutableListOf<Long>()
        val file = feed.download(release, folder.root, NetworkCall(), progress::add)
        assertArrayEquals(bytes, file.readBytes())
        assertEquals(bytes.size.toLong(), progress.last())
    }

    @Test fun downloadWithTheWrongChecksumLeavesNothingBehind() = serving(apk = "apX".toByteArray()) { feed ->
        val release = feed.current(6, signer, NetworkCall())!!
        assertThrows(IOException::class.java) { feed.download(release, folder.root, NetworkCall()) {} }
        assertEquals(emptyList<Any>(), leftovers())
    }

    @Test fun downloadOfTheWrongSizeIsRefusedAndLeavesNothingBehind() = serving(apk = ByteArray(9)) { feed ->
        val release = feed.current(6, signer, NetworkCall())!!
        assertThrows(IllegalArgumentException::class.java) { feed.download(release, folder.root, NetworkCall()) {} }
        assertEquals(emptyList<Any>(), leftovers())
    }

    @Test fun cancelledDownloadStopsAndLeavesNothingBehind() = serving { feed ->
        val release = feed.current(6, signer, NetworkCall())!!
        val call = NetworkCall().apply { cancel() }
        assertThrows(CancellationException::class.java) { feed.download(release, folder.root, call) {} }
        assertEquals(emptyList<Any>(), leftovers())
    }

    @Test fun oversizedReceiptIsRefused() = serving(current = receipt().put("padding", "x".repeat(70_000)).toString()) { feed ->
        assertThrows(IOException::class.java) { feed.current(6, signer, NetworkCall()) }
    }

    // Installer results

    @Test fun installerFailuresReadPlainlyAndKeepUnknownDetailShort() {
        assertEquals("The update wasn’t confirmed, so nothing changed.",
            installFailure(PackageInstaller.STATUS_FAILURE_ABORTED, "INSTALL_FAILED_ABORTED: User rejected permissions"))
        assertEquals("Android couldn’t install the update (code 1).", installFailure(PackageInstaller.STATUS_FAILURE, " "))
        assertEquals(200, installFailure(PackageInstaller.STATUS_FAILURE, "x".repeat(900)).length)
    }
}

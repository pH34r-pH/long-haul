package org.longhaul.android.data

import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.security.MessageDigest
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class UpdatesTest {
    private val signer = "a".repeat(64)
    private val bytes = "apk".toByteArray()
    private val sha = MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it.toInt() and 0xff) }

    private fun receipt(version: Int = 7, signerSha: String = signer, size: Int = bytes.size, name: String = "long-haul-$version.apk") = JSONObject(
        """{"schemaVersion":1,"kind":"long-haul-android-release","packageId":"org.longhaul.android","versionCode":$version,
        "versionName":"0.$version","signerSha256":"$signerSha","apk":{"fileName":"$name","sizeBytes":$size,"sha256":"$sha"}}""",
    )

    @Test fun newerReleaseFromTheSameSignerIsOffered() {
        assertEquals(7L, parseReceipt(receipt(), installedVersion = 6, installedSigner = signer)?.versionCode)
    }

    @Test fun currentOrOlderReleaseIsNotOffered() {
        assertNull(parseReceipt(receipt(), installedVersion = 7, installedSigner = signer))
        assertNull(parseReceipt(receipt(), installedVersion = 9, installedSigner = signer))
    }

    @Test fun differentSignerIsRejectedBeforeAnyDownload() {
        assertThrows(SignerMismatch::class.java) { parseReceipt(receipt(signerSha = "b".repeat(64)), 1, signer) }
    }

    @Test fun malformedReceiptsAreRejected() {
        assertThrows(IllegalArgumentException::class.java) { parseReceipt(receipt(name = "../evil.apk"), 1, signer) }
        assertThrows(IllegalArgumentException::class.java) { parseReceipt(receipt(size = 0), 1, signer) }
        assertThrows(IllegalArgumentException::class.java) { parseReceipt(receipt(version = 0), 1, signer) }
    }

    @Test fun downloadMustMatchSizeAndChecksum() {
        val release = parseReceipt(receipt(), 1, signer)!!
        val ok = ByteArrayOutputStream()
        assertTrue(copyAndVerify(ByteArrayInputStream(bytes), ok, release))
        assertFalse(copyAndVerify(ByteArrayInputStream("apX".toByteArray()), ByteArrayOutputStream(), release))
        assertFalse(copyAndVerify(ByteArrayInputStream(bytes + 1), ByteArrayOutputStream(), release))
        assertFalse(copyAndVerify(ByteArrayInputStream(bytes.copyOf(2)), ByteArrayOutputStream(), release))
    }
}

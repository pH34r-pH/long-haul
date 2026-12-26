package org.longhaul.android.data

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import java.nio.charset.StandardCharsets.UTF_8
import java.security.KeyStore
import java.util.Base64
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/**
 * Keeps the T3 access token across restarts, encrypted with a key that never leaves the Android Keystore.
 * The token is bound to the endpoint it was issued for; any failure reads as "no token".
 */
internal class TokenStore(context: Context) {
    private val prefs = context.getSharedPreferences("long-haul-credentials", Context.MODE_PRIVATE)

    fun load(endpoint: String): String? = runCatching {
        if (prefs.getString(ENDPOINT, null) != endpoint) return null
        val iv = decode(prefs.getString(IV, null) ?: return null)
        val sealed = decode(prefs.getString(TOKEN, null) ?: return null)
        val cipher = Cipher.getInstance(TRANSFORMATION)
        cipher.init(Cipher.DECRYPT_MODE, key(), GCMParameterSpec(128, iv))
        cipher.updateAAD(endpoint.toByteArray(UTF_8))
        String(cipher.doFinal(sealed), UTF_8)
    }.getOrNull()

    fun save(endpoint: String, token: String) {
        runCatching {
            val cipher = Cipher.getInstance(TRANSFORMATION)
            cipher.init(Cipher.ENCRYPT_MODE, key())
            cipher.updateAAD(endpoint.toByteArray(UTF_8))
            val sealed = cipher.doFinal(token.toByteArray(UTF_8))
            prefs.edit().putString(ENDPOINT, endpoint).putString(IV, encode(cipher.iv)).putString(TOKEN, encode(sealed)).apply()
        }.onFailure { clear() }
    }

    fun clear() {
        prefs.edit().clear().apply()
    }

    private fun key(): SecretKey {
        val store = KeyStore.getInstance(KEYSTORE).apply { load(null) }
        (store.getKey(ALIAS, null) as? SecretKey)?.let { return it }
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, KEYSTORE)
        generator.init(KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .build())
        return generator.generateKey()
    }

    private fun encode(bytes: ByteArray) = Base64.getEncoder().encodeToString(bytes)
    private fun decode(text: String) = Base64.getDecoder().decode(text)

    private companion object {
        const val KEYSTORE = "AndroidKeyStore"
        const val ALIAS = "long-haul-t3-token"
        const val TRANSFORMATION = "AES/GCM/NoPadding"
        const val ENDPOINT = "endpoint"
        const val IV = "iv"
        const val TOKEN = "token"
    }
}

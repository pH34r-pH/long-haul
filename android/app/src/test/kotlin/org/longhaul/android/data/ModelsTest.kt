package org.longhaul.android.data

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class ModelsTest {
    private val models = parseModels(JSONObject("""{"providers":[
        {"providerInstanceId":"claude","driverKind":"claudeAgent","displayName":"Claude","constraints":[],"models":[
          {"id":"big","label":"Big","options":[{"id":"effort","values":["low","medium","high"],"default":"medium"},{"id":"ultracode","values":[false,true]}]},
          {"id":"plain"}]},
        {"providerInstanceId":"codex","driverKind":"codex","models":[
          {"id":"sol","options":[{"id":"reasoningEffort","values":["low","ultra"],"default":"low"}]}]},
        {"providerInstanceId":"off","driverKind":"off","constraints":["Provider instance is disabled."],"models":[{"id":"x"}]}
    ]}"""))
    private val big = models[0]
    private val plain = models[1]
    private val sol = models[2]

    @Test fun readsEachProvidersNameForEffortAndSkipsDisabledProviders() {
        assertEquals(listOf("big", "plain", "sol"), models.map { it.id })
        assertEquals("effort", big.effort?.optionId)
        assertEquals("reasoningEffort", sol.effort?.optionId)
        assertNull(plain.effort)
    }

    @Test fun aThinkingSwitchCountsAsEffort() {
        val local = parseModels(JSONObject("""{"providers":[{"providerInstanceId":"fleet","driverKind":"pi","models":[
            {"id":"small","options":[{"id":"thinking","values":["off","high"],"default":"off"}]}]}]}""")).single()
        assertEquals(mapOf("thinking" to "high"), select(local, null, "high").options)
        assertEquals("Thinking off", local.effort?.summary("off"))
        assertEquals("Extra high", big.effort?.summary("xhigh"))
    }

    @Test fun changingEffortKeepsTheThreadsOtherOptions() {
        val current = Selection("claude", "big", mapOf("effort" to "low", "ultracode" to true))
        assertEquals(mapOf("effort" to "high", "ultracode" to true), select(big, current, "high").options)
    }

    @Test fun changingModelKeepsEffortOnlyWhereItIsOffered() {
        val current = Selection("claude", "big", mapOf("effort" to "high", "ultracode" to true))
        assertEquals(mapOf("reasoningEffort" to "low"), select(sol, current, "high").options)
        assertEquals(mapOf("reasoningEffort" to "ultra"), select(sol, current, "ultra").options)
        assertEquals(emptyMap<String, Any>(), select(plain, current, "high").options)
    }

    @Test fun aSelectionSurvivesTheRoundTrip() {
        val run = Selection("claude", "big", mapOf("effort" to "high", "ultracode" to false))
        assertEquals(run, parseSelection(JSONObject(run.toJson().toString())))
        assertEquals("high", effortOf(run, big))
        assertEquals("medium", effortOf(Selection("claude", "big"), big))
        assertEquals("Extra high", effortLabel("xhigh"))
    }
}

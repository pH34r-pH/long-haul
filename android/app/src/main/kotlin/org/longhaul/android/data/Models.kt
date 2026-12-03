package org.longhaul.android.data

import org.json.JSONArray
import org.json.JSONObject

/** A model's reasoning-effort setting. Providers give the option different names. */
internal data class Effort(val optionId: String, val values: List<String>, val default: String?)

internal data class Model(
    val providerId: String, val provider: String, val id: String, val label: String, val effort: Effort? = null,
)

/** What a thread runs with, in T3's terms. Option values are strings or booleans. */
internal data class Selection(val providerId: String, val model: String, val options: Map<String, Any> = emptyMap())

private val effortOptions = setOf("effort", "reasoningEffort", "thought_level", "thinking")

internal fun Model.matches(selection: Selection?) = selection != null && selection.providerId == providerId && selection.model == id

/** The effort a selection will run at: its own setting, otherwise the model's default. */
internal fun effortOf(selection: Selection?, model: Model?): String? {
    val setting = model?.effort ?: return null
    return (selection?.options?.get(setting.optionId) as? String)?.takeIf { it in setting.values } ?: setting.default
}

/** Keeps the wanted effort where the model offers it. Other options stay only with the model they were set on. */
internal fun select(model: Model, current: Selection?, effort: String?): Selection {
    val kept = if (model.matches(current)) current?.options.orEmpty() else emptyMap()
    val setting = model.effort ?: return Selection(model.providerId, model.id, kept)
    val value = effort?.takeIf { it in setting.values } ?: setting.default
    val options = if (value == null) kept - setting.optionId else kept + (setting.optionId to value)
    return Selection(model.providerId, model.id, options)
}

internal fun effortLabel(value: String): String =
    if (value == "xhigh") "Extra high" else value.replaceFirstChar(Char::uppercaseChar)

/** What the closed control says. A bare "Off" would not say what is off. */
internal fun Effort.summary(value: String): String =
    if (optionId == "thinking") "Thinking ${effortLabel(value).lowercase()}" else effortLabel(value)

internal fun Selection.toJson(): JSONObject {
    val result = json("instanceId" to providerId, "model" to model)
    if (options.isEmpty()) return result
    val list = JSONArray()
    for ((id, value) in options) list.put(json("id" to id, "value" to value))
    return result.put("options", list)
}

internal fun parseSelection(value: JSONObject): Selection = Selection(
    value.getString("instanceId"), value.getString("model"),
    value.optJSONArray("options").objects().associate { it.getString("id") to it.get("value") },
)

private fun parseEffort(model: JSONObject): Effort? {
    val option = model.optJSONArray("options").objects().firstOrNull { it.optString("id") in effortOptions } ?: return null
    val values = option.optJSONArray("values") ?: return null
    return Effort(option.getString("id"), List(values.length()) { values.getString(it) }, option.stringOrNull("default"))
}

private fun disabled(provider: JSONObject): Boolean {
    val constraints = provider.optJSONArray("constraints") ?: return false
    return (0 until constraints.length()).any { constraints.optString(it).contains("is disabled") }
}

/** Reads `orchestrator_capabilities`, leaving out providers that T3 has switched off. */
internal fun parseModels(capabilities: JSONObject): List<Model> =
    capabilities.getJSONArray("providers").objects().filterNot(::disabled).flatMap { provider ->
        val instance = provider.getString("providerInstanceId")
        val name = provider.stringOrNull("displayName") ?: provider.getString("driverKind")
        provider.optJSONArray("models").objects().map {
            val id = it.getString("id")
            Model(instance, name, id, it.stringOrNull("label") ?: id, parseEffort(it))
        }
    }

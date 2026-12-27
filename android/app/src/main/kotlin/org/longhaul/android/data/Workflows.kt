package org.longhaul.android.data

internal data class Field(
    val key: String, val label: String, val hint: String,
    val required: Boolean = true, val multiline: Boolean = false,
)

private val repository = Regex("""^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$""")
private val issueReference = Regex("""^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+$""")
private val issueUrl = Regex("""^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/issues/\d+/?$""")
internal const val MAX_PROMPT_CHARS = 100_000

/** The four core stories. Each turns a few structured fields into one T3 prompt. */
internal enum class Workflow(val chip: String, val title: String, val action: String, val fields: List<Field>) {
    Research("Research paper", "Research a paper", "Start research", listOf(
        Field("paper", "Paper title or link", "arxiv.org/abs/1706.03762"),
        Field("focus", "Focus", "What should the breakdown emphasise?", required = false, multiline = true),
    )),
    Iterate("Iterate idea", "Iterate on an idea", "Start drafting", listOf(
        Field("title", "Working title", "Phone compute policy", required = false),
        Field("idea", "The idea", "Describe it, or paste a draft", multiline = true),
    )),
    Spec("Spec → issues", "Spec → issues", "Write the spec", listOf(
        Field("repo", "Repository", "owner/name"),
        Field("design", "Design document", "Paste the design, or a link to it", multiline = true),
    )),
    Implement("Implement", "Implement an issue", "Start implementing", listOf(
        Field("issue", "Issue", "owner/name#123 or the issue URL"),
        Field("notes", "Notes", "Constraints or hints", required = false, multiline = true),
    ));

    /** Returns a user-facing problem with the inputs, or null when they can be submitted. */
    fun problem(values: Map<String, String>): String? {
        val value = { key: String -> values[key].orEmpty().trim() }
        fields.firstOrNull { it.required && value(it.key).isEmpty() }?.let { return "Enter ${it.label.lowercase()}." }
        return when {
            this == Spec && !repository.matches(value("repo")) -> "Enter the repository as owner/name."
            this == Implement && !(issueReference.matches(value("issue")) || issueUrl.matches(value("issue"))) ->
                "Enter the issue as owner/name#123 or a GitHub issue URL."
            prompt(values).length > MAX_PROMPT_CHARS -> "That is too long to send. Shorten it below 100,000 characters."
            else -> null
        }
    }

    fun threadTitle(values: Map<String, String>): String {
        val subject = when (this) {
            Research -> values["paper"]
            Iterate -> values["title"]?.takeIf(String::isNotBlank) ?: values["idea"]
            Spec -> values["repo"]
            Implement -> values["issue"]
        }.orEmpty().trim().lineSequence().firstOrNull().orEmpty()
        return "$title · $subject".take(72)
    }

    fun prompt(values: Map<String, String>): String {
        val v = { key: String -> values[key].orEmpty().trim() }
        val optional = { key: String, heading: String -> v(key).takeIf(String::isNotEmpty)?.let { "\n\n$heading\n$it" }.orEmpty() }
        return when (this) {
            Research -> "Research this paper: ${v("paper")}\n\n" +
                "Read the full text, its methods, and the work it cites. Write a Markdown breakdown with these sections: " +
                "Summary, Hypothesis, Methods, Results, Citations and related work, Limitations. Support key claims with short " +
                "verbatim quotes, check every quote against the source, and flag any you cannot verify." + optional("focus", "Focus:")
            Iterate -> "Help me iterate on this idea" + v("title").let { if (it.isEmpty()) "" else ": $it" } + ".\n\n" +
                "Keep one Markdown draft in the workspace and update it after each of my replies. After each revision, " +
                "summarise what changed and ask what to refine next.\n\nIdea:\n${v("idea")}"
            Spec -> "Turn this design into a specification for ${v("repo")} using Specified Development: " +
                "spec, then plan, then independent tests, then tasks. Then create one GitHub issue in ${v("repo")} per task, " +
                "with acceptance criteria and dependencies.\n\nDesign:\n${v("design")}"
            Implement -> "Implement GitHub issue ${v("issue")}. Work on a new branch, add or update tests, run the " +
                "repository's checks, and open a draft pull request that references the issue." + optional("notes", "Notes:")
        }
    }
}

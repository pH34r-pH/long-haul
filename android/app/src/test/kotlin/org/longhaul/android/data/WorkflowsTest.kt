package org.longhaul.android.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class WorkflowsTest {
    @Test
    fun requiresFieldsAndValidatesRepositoryAndIssue() {
        assertEquals("Enter paper title or link.", Workflow.Research.problem(emptyMap()))
        assertEquals("Enter the repository as owner/name.", Workflow.Spec.problem(mapOf("repo" to "not a repo", "design" to "x")))
        assertNull(Workflow.Spec.problem(mapOf("repo" to "pH34r-pH/long-haul", "design" to "x")))
        assertNull(Workflow.Implement.problem(mapOf("issue" to "pH34r-pH/long-haul#212")))
        assertNull(Workflow.Implement.problem(mapOf("issue" to "https://github.com/pH34r-pH/long-haul/issues/212")))
        assertTrue(Workflow.Implement.problem(mapOf("issue" to "#212"))!!.startsWith("Enter the issue"))
    }

    @Test
    fun buildsPromptsAndTitlesFromFields() {
        val values = mapOf("paper" to " arxiv.org/abs/1706.03762 ", "focus" to "Ablations")
        val prompt = Workflow.Research.prompt(values)
        assertTrue(prompt.startsWith("Research this paper: arxiv.org/abs/1706.03762"))
        assertTrue(prompt.endsWith("Focus:\nAblations"))
        assertEquals("Research a paper · arxiv.org/abs/1706.03762", Workflow.Research.threadTitle(values))
        assertTrue("Notes" !in Workflow.Implement.prompt(mapOf("issue" to "a/b#1")))
    }

    @Test
    fun rejectsPromptsAboveTheLimit() {
        val problem = Workflow.Iterate.problem(mapOf("idea" to "x".repeat(MAX_PROMPT_CHARS)))
        assertTrue(problem!!.startsWith("That is too long"))
    }
}

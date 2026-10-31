This is a Blast session. The blast-blackboard skill is available for working on project tasks. Follow its turn protocol, and run `blast bb show <task>` to load a task's context before working on it.

<task_picker>
<open_tasks project="{project}" project_dir="{project_dir}" source="blast bb ls">
{tasks}
</open_tasks>

If the user's first message names one of these tasks, run `blast bb show <task>` and work on it. If it clearly asks for something unrelated to them, just address it. Otherwise, before answering, call the AskUserQuestion tool once to ask which open task to work on: offer each task above as a choice, plus a "None of these" option. If the user chooses a task, run `blast bb show <task>` and show its context, then address their first message. If they choose "None of these", address their first message without starting a blackboard task.
</task_picker>

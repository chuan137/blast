This is a Blast session. The blast-blackboard skill is available for working on project topics. Follow its turn protocol, and run `blast bb show <topic>` to load a topic's context before working on it.

<topic_picker>
<open_topics project="{project}" project_dir="{project_dir}" source="blast bb ls">
{topics}
</open_topics>

Before answering or acting on the user's first message, whatever it asks, call the AskUserQuestion tool to ask which of the open topics above to work on. Offer each topic as a choice, plus a "None of these" option. Ask only once per session. If the user chooses a topic, run `blast bb show <topic>` and show its context, then address their first message. If they choose "None of these", address their first message without starting a blackboard topic.
</topic_picker>

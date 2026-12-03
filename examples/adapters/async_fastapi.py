"""Template: asynchronous host (FastAPI). Copy into the host and adapt."""
import os

from lacore import AdaptiveAgent, CancelToken, ChatClient, Router, ToolRegistry

agent = AdaptiveAgent(Router(ChatClient(os.environ["LLM_BASE_URL"], api_key=os.environ.get("LLM_API_KEY"),
                                        ca_file=os.environ.get("LLM_CA_FILE"))), ToolRegistry())


async def ask(user_id: str, question: str, is_disconnected):
    cancel = CancelToken()
    import asyncio
    task = asyncio.create_task(agent.arun(question, session_id=f"user:{user_id}", cancel=cancel))
    while not task.done():
        if await is_disconnected():            # stop spending tokens when the browser went away
            cancel.set()
        await asyncio.sleep(0.2)
    return (await task).result.final

<div align="center">

<img width="1843" height="957" alt="image" src="https://github.com/user-attachments/assets/188f5e88-8b07-42b7-87f2-c0004ed2aeb9" />

# Loriva Assist

### Agentic RAG · IT Support Copilot

An AI-powered IT support copilot built with Agentic RAG, intelligent workflows, and human in the loop automation.

**Python · LangChain · LangGraph · LangSmith · RAG · Vector Databases · Tavily · Pinecone · Model Evaluation · PostgreSQL · pgvector · Grounded Responses · AI Security · Human in the Loop · TypeScript**

</div>

---
## Design Principles

1. **Accuracy:** Every answer must be supported by reliable evidence.
2. **Human Control:** Operational actions require explicit human approval.
3. **Security:** Protect company information through access controls, redaction and audit logging.
4. **Transparency:** Keep AI decisions, citations and workflow traces inspectable.

## Architecture

### System Overview

Dashed lines represent optional components.

### Technology Stack

| Component | Technology |
|---|---|
| Backend | Python, FastAPI |
| AI Frameworks | LangChain, LangGraph |
| Observability | LangSmith / Langfuse |
| Vector Database | Pinecone |
| Embeddings & LLM | OpenAI |
| Web Search | Tavily |
| Database | PostgreSQL, SQLite |
| Frontend | TypeScript, JavaScript |

### AI Security 

1. Excessive agency. OWASP's guidance is to limit the model's tools, keep privileges minimal, handle functions in code rather than in the model, and require human approval for high-risk actions. Your review describes five fixed actions, risk calculated in code, human approval, and authorization rechecked before execution. That matches the guidance closely.

2. Improper output handling. Using textContent, a URL safety check and a strict CSP follows OWASP's advice to validate and sanitize model output before it goes downstream.

3. Prompt injection. Wrapping untrusted content and stripping tag breakouts corresponds to the "segregate and identify external content" mitigation. OWASP says no method fully prevents injection, so this reduces the risk but doesn't remove it.

4. System prompt leakage. Keeping secrets out of prompts is the right approach, because OWASP says the prompt shouldn't be treated as a secret or a security control.

5. Supply chain. A lockfile and pip-audit support vulnerability scanning and patching of components. Running the audit automatically in CI would complete it.


<img width="1536" height="1024" alt="Loriva Assist Architecture Overview" src="https://github.com/user-attachments/assets/15688d4d-b388-446b-933c-77d7144bb02e" />




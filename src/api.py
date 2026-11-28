from fastapi import FastAPI
from pydantic import BaseModel


app = FastAPI(title="Code Search RAG")

class QueryRequest(BaseModel):
    question: str

class QueryResponse(BaseModel):
    answer:str
    sources:list[str] = []


@app.get("/")
def health_check():
    return {"status":"OK"}

@app.post("/query", response_model=QueryResponse)
def query_rag(request: QueryRequest):
    return QueryResponse(
        answer=f"You asked {request.question} (RAG logic is WIP)",
        sources=[]
    )


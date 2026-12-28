"use client";

import { FormEvent, useEffect, useState, useRef, type ReactNode } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import Image from "next/image";
import { Icon } from "./ui";
import { PlatformIcon } from "./PlatformIcon";

import { StructuredAnswerCard } from "@/components/StructuredAnswerCard";
import { getChatHistory, streamChatResponse } from "@/lib/api";
import { ApiError } from "@/lib/auth-transport";
import { describeApiError, timedSignal } from "@/lib/lifecycle";
import {
  clearChatSessionId,
  getChatDraft,
  getChatSessionId,
  getPendingChatSubmission,
  setPendingChatSubmission,
  type PendingChatSubmission,
  setChatDraft,
  setChatSessionId,
} from "@/lib/app-session";
import type {
  ChatCitation,
  ChatMessage,
  StoredChatMessage,
  StructuredAnswerPayload,
} from "@/types/project";

const SUGGESTED_QUESTIONS = ["Which video has more views?", "Which has higher engagement?", "Compare their opening hooks.", "What should Content 1 improve?"];

type CreatorChatPanelProps = {
  projectId: string | null;
  indexReady: boolean;
  allowLimited?: boolean;
  allowance?: ReactNode;
  onResponseComplete?: () => void;
  promptsRemaining?: number | null;
  onPromptsRemaining?: (value: number) => void;
};

export function CreatorChatPanel({
  projectId,
  indexReady,
  allowLimited = false,
  allowance,
  onResponseComplete,
  promptsRemaining,
  onPromptsRemaining,
}: CreatorChatPanelProps) {
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState("");
  const [isStreaming, setIsStreaming] = useState(false);
  const [isRestoringSession, setIsRestoringSession] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState<PendingChatSubmission | null>(null);
  const [, setCurrentAssistantText] = useState("");
  const [, setCurrentCitations] = useState<ChatCitation[]>([]);
  const scrollRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const followRef = useRef(true);
  const activeStream = useRef<AbortController | null>(null);
  const [showLatest, setShowLatest] = useState(false);
  useEffect(() => {
    if (followRef.current && scrollRef.current)
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
  }, [messages, isStreaming]);
  const canChat = Boolean(projectId && (indexReady || allowLimited) && !isRestoringSession
    && promptsRemaining !== null && promptsRemaining !== 0 && !pending);

  useEffect(() => {
    let isActive = true;
    const historyRequest = new AbortController();
    const restoreTimer = window.setTimeout(() => {
      setSessionId(null);
      setMessages([]);
      setCurrentAssistantText("");
      setCurrentCitations([]);
      setError(null);
      setPending(projectId ? getPendingChatSubmission(projectId) : null);

      if (!projectId) {
        setInput("");
        setIsRestoringSession(false);
        return;
      }

      const restoredDraft = getChatDraft(projectId);
      const restoredSessionId = getChatSessionId(projectId);

      setInput(restoredDraft ?? "");

      if (!restoredSessionId) {
        setIsRestoringSession(false);
        return;
      }

      setIsRestoringSession(true);

      getChatHistory(projectId, restoredSessionId, timedSignal(historyRequest.signal))
        .then((history) => {
          if (!isActive) {
            return;
          }

          setSessionId(history.session_id);
          setMessages(
            history.messages
              .filter((message) => message.role !== "system")
              .map(chatHistoryMessage),
          );
        })
        .catch((error) => {
          if (!isActive) {
            return;
          }

          setError(describeApiError(error, "Previous messages could not be restored."));
          if (error instanceof ApiError && error.status === 404) {
            clearChatSessionId(projectId);
            setSessionId(null);
          } else {
            setSessionId(restoredSessionId);
          }
          setMessages([]);
        })
        .finally(() => {
          if (isActive) {
            setIsRestoringSession(false);
          }
        });
    }, 0);

    return () => {
      isActive = false;
      historyRequest.abort();
      activeStream.current?.abort();
      activeStream.current = null;
      window.clearTimeout(restoreTimer);
    };
  }, [projectId]);

  useEffect(() => {
    if (!projectId) {
      return;
    }

    setChatDraft(projectId, input);
  }, [input, projectId]);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();

    if (!projectId) {
      setError("Analyze content before starting the chat.");
      return;
    }

    if (!canChat) {
      setError(promptsRemaining === 0 ? "This comparison has no prompts remaining." : "The Assistant is not ready to accept a new prompt.");
      return;
    }

    const question = input.trim();

    if (!question || activeStream.current) {
      return;
    }

    const submission = {
      message: question,
      session_id: sessionId ?? window.crypto.randomUUID(),
      submission_id: window.crypto.randomUUID(),
    };
    setPendingChatSubmission(projectId, submission);
    setPending(submission);
    await deliverSubmission(projectId, submission, false);
  }

  async function deliverSubmission(projectId: string, submission: PendingChatSubmission, reconnecting: boolean) {
    if (activeStream.current) return;
    const controller = new AbortController();
    activeStream.current = controller;
    followRef.current = true;
    if (!reconnecting) setInput("");
    setError(null);
    setIsStreaming(true);
    setCurrentAssistantText("");
    setCurrentCitations([]);
    if (!reconnecting) setMessages((previousMessages) => [
      ...previousMessages,
      {
        role: "user",
        content: submission.message,
      },
      {
        role: "assistant",
        content: "",
        citations: [],
      },
    ]);

    let streamCompleted = false;
    let disposition: "complete" | "partial" | "failed" | "running" | undefined;
    let accepted = false;
    try {
      await streamChatResponse(
        projectId,
        submission,
        {
          onDone: () => {
            streamCompleted = true;
          },
          onDisposition: (status) => {
            disposition = status;
          },
          onSubmission: (remaining) => {
            accepted = true;
            onPromptsRemaining?.(remaining);
          },
          onSession: (nextSessionId) => {
            setSessionId(nextSessionId);
            setChatSessionId(projectId, nextSessionId);
          },
          onToken: (text) => {
            if (reconnecting) return;
            setCurrentAssistantText((currentText) => currentText + text);
            setMessages((previousMessages) =>
              updateLastAssistantMessage(previousMessages, {
                appendText: text,
              }),
            );
          },
          onCitations: (citations) => {
            if (reconnecting) return;
            setCurrentCitations(citations);
            setMessages((previousMessages) =>
              updateLastAssistantMessage(previousMessages, {
                citations,
              }),
            );
          },
          onStructuredAnswer: (structuredAnswer) => {
            if (reconnecting) return;
            setMessages((previousMessages) =>
              updateLastAssistantMessage(previousMessages, {
                structuredAnswer,
              }),
            );
          },
          onError: (error) => {
            setError(getErrorMessage(error));
          },
        },
        controller.signal,
      );
      if (controller.signal.aborted) return;
      if (disposition === "running") {
        setError("This prompt is still running. Check its response again in a moment.");
      } else if (disposition || streamCompleted) {
        if (reconnecting) {
          const history = await getChatHistory(projectId, submission.session_id, timedSignal(controller.signal));
          setMessages(history.messages.filter((message) => message.role !== "system").map(chatHistoryMessage));
        }
        setPendingChatSubmission(projectId, null);
        setPending(null);
      } else {
        setError(
          (current) =>
            current ??
            "The response ended early. Reconnect to check this prompt.",
        );
      }
    } catch (caughtError) {
      if (!controller.signal.aborted) {
        if (!accepted && caughtError instanceof ApiError && [400,401,403,404,409,413,422,429].includes(caughtError.status)) {
          setPendingChatSubmission(projectId, null);
          setPending(null);
          if (!reconnecting) setMessages((previous) => previous.slice(0, -2));
          setInput(submission.message);
        }
        setError(getErrorMessage(caughtError));
      }
    } finally {
      if (activeStream.current === controller) {
        activeStream.current = null;
        setIsStreaming(false);
        onResponseComplete?.();
      }
    }
  }

  return (
    <section className="chat-panel" aria-label="Evidence-grounded conversation">
      <div className="chat-top">
        <span className="platform-label">
          <Icon name="shield" size={16} />
          AI Assistant
        </span>
        {allowance}
      </div>
      <div
        className="chat-messages"
        ref={scrollRef}
        tabIndex={0}
        aria-label="Conversation messages"
        onScroll={() => {
          const el = scrollRef.current;
          if (el) {
            followRef.current =
              el.scrollHeight - el.scrollTop - el.clientHeight < 100;
            setShowLatest(!followRef.current);
          }
        }}
      >
        {isRestoringSession ? (
          <p role="status">Restoring this session...</p>
        ) : messages.length === 0 ? (
          <div className="chat-welcome">
            <p className="eyebrow">Start with the evidence</p>
            <h2 className="text-2xl">What would you like to understand?</h2>
            <p className="muted text-sm mt-3 mb-6">
              Ask about performance, hooks or improvements.
            </p>
            <div className="chat-starters">
              {SUGGESTED_QUESTIONS.slice(0, 4).map((q) => (
                <button
                  className="button-secondary"
                  key={q}
                  disabled={!canChat || isStreaming}
                  onClick={() => {
                    setInput(q);
                    inputRef.current?.focus();
                  }}
                >
                  {q}
                </button>
              ))}
            </div>
          </div>
        ) : (
          messages.map((message, index) => (
            <ChatMessageBubble
              key={index}
              message={message}
              isStreaming={isStreaming && index === messages.length - 1}
            />
          ))
        )}
      </div>
      {showLatest && (
        <button
          className="button-quiet latest-button"
          onClick={() => {
            followRef.current = true;
            scrollRef.current?.scrollTo({
              top: scrollRef.current.scrollHeight,
              behavior: "instant",
            });
            setShowLatest(false);
          }}
        >
          Jump to latest
        </button>
      )}
      <div className="chat-composer">
        <p className="sr-only" role="status">
          {isStreaming
            ? "Response streaming"
            : error
              ? "Response failed"
              : messages.length
                ? "Response ready"
                : "Ready for a question"}
        </p>
        {promptsRemaining === 0 && <p className="muted text-sm">You’ve used all available prompts for this comparison. Your conversation is still available.</p>}
        {!canChat && !isRestoringSession && !pending && promptsRemaining !== 0 && (
          <p className="muted text-sm">
            {promptsRemaining === null ? "Waiting for the Assistant prompt allowance." : "Verify the comparison before chatting."}
          </p>
        )}
        {pending && !isStreaming && projectId && promptsRemaining !== null && (
          <button type="button" className="button-quiet" onClick={() => void deliverSubmission(projectId, pending, true)}>
            Reconnect to response
          </button>
        )}
        {error && (
          <div role="alert" className="notice notice-error mb-3">
            {error}
            {!pending && promptsRemaining !== 0 && <button
              className="button-quiet"
              onClick={() => {
                const last = [...messages]
                  .reverse()
                  .find((m) => m.role === "user");
                setInput(last?.content ?? "");
                inputRef.current?.focus();
              }}
            >
              Edit and retry
            </button>}
          </div>
        )}
        <form onSubmit={handleSubmit}>
          <label htmlFor="chat-question" className="sr-only">
            Ask about this comparison
          </label>
          <div className="composer-field">
            <textarea
              ref={inputRef}
              id="chat-question"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              disabled={!canChat || isStreaming}
              rows={2}
              placeholder="Ask about this comparison..."
              onKeyDown={(e) => {
                if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
                  e.preventDefault();
                  e.currentTarget.form?.requestSubmit();
                }
              }}
            />
            <button
              type="submit"
              className="button-primary composer-send"
              aria-label={isStreaming ? "Responding..." : "Send question"}
              disabled={!canChat || isStreaming || !input.trim()}
            >
              {isStreaming ? (
                <span className="stream-dots" aria-hidden="true">
                  ...
                </span>
              ) : (
                <Icon name="arrow" size={20} />
              )}
            </button>
          </div>
          <p className="composer-hint">
            Ctrl / Cmd + Enter to send.
          </p>
        </form>

      </div>
    </section>
  );
}

function AssistantMarkdown({ content }: { content: string }) {
  return (
    <div className="answer-prose mt-2 text-sm leading-6">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        skipHtml
        disallowedElements={["img"]}
        components={{
          table: ({ children }) => (
            <div className="table-scroll">
              <table>{children}</table>
            </div>
          ),
          // Headings
          h1: ({ children }) => (
            <h1 className="mt-4 mb-1 text-base font-bold text-slate-950 first:mt-0">
              {children}
            </h1>
          ),
          h2: ({ children }) => (
            <h2 className="mt-4 mb-1 text-base font-semibold text-slate-950 first:mt-0">
              {children}
            </h2>
          ),
          h3: ({ children }) => (
            <h3 className="mt-3 mb-1 text-sm font-semibold text-slate-900 first:mt-0">
              {children}
            </h3>
          ),
          // Paragraphs
          p: ({ children }) => <p className="mb-2 last:mb-0">{children}</p>,
          // Unordered lists
          ul: ({ children }) => (
            <ul className="mb-2 ml-4 list-disc space-y-0.5 last:mb-0">
              {children}
            </ul>
          ),
          // Ordered lists
          ol: ({ children }) => (
            <ol className="mb-2 ml-4 list-decimal space-y-0.5 last:mb-0">
              {children}
            </ol>
          ),
          li: ({ children, node }) => node?.children.length ? <li className="leading-6">{children}</li> : null,
          // Bold / italic
          strong: ({ children }) => (
            <strong className="font-semibold text-slate-950">{children}</strong>
          ),
          em: ({ children }) => (
            <em className="italic text-slate-700">{children}</em>
          ),
          // Horizontal rule (--- separators)
          hr: () => <hr className="my-3 border-slate-200" />,
          // Inline code
          code: ({ children, className }) => {
            const isBlock = Boolean(className);
            return isBlock ? (
              <code className="block rounded-md bg-slate-100 px-3 py-2 font-mono text-xs text-slate-800">
                {children}
              </code>
            ) : (
              <code className="rounded bg-slate-100 px-1 py-0.5 font-mono text-xs text-slate-800">
                {children}
              </code>
            );
          },
          // Block quote
          blockquote: ({ children }) => (
            <blockquote className="my-2 border-l-4 border-teal-400 pl-3 text-slate-600">
              {children}
            </blockquote>
          ),
        }}
      >
        {content}
      </ReactMarkdown>
    </div>
  );
}

function ChatMessageBubble({
  message,
  isStreaming,
}: {
  message: ChatMessage;
  isStreaming: boolean;
}) {
  const isUser = message.role === "user";

  return (
    <article
      className={`chat-message ${isUser ? "message-user" : "message-assistant"}`}
    >
      {isUser ? (
        <p className="text-xs font-semibold uppercase text-slate-500">You</p>
      ) : (
        <div className="assistant-author">
          <Image
            src="/Logo/Logo.png"
            width={25}
            height={25}
            alt=""
            loading="eager"
          />
          <span>CreatorLens AI</span>
          {isStreaming && <span role="status">Generating</span>}
        </div>
      )}
      {isUser ? (
        <p className="mt-2 whitespace-pre-wrap text-sm leading-6 text-slate-800">
          {message.content}
        </p>
      ) : message.structuredAnswer ? (
        <StructuredAnswerCard payload={message.structuredAnswer} />
      ) : message.content ? (
        <AssistantMarkdown content={message.content} />
      ) : isStreaming ? (
        <p className="mt-2 text-sm leading-6 text-slate-400">Thinking...</p>
      ) : null}
      {!isUser && !message.structuredAnswer && message.citations && message.citations.length > 0 ? (
        <CitationList citations={message.citations} />
      ) : null}
    </article>
  );
}

function CitationList({ citations }: { citations: ChatCitation[] }) {
  return (
    <details className="retrieved-citations chat-answer-disclosure">
      <summary>Sources ({citations.length})</summary>
      <ol className="mt-2 grid gap-2">
        {citations.map((citation, index) => (
          <li
            key={`${citation.citation_label}-${index}`}
            className="rounded-md border border-slate-200 bg-slate-50 px-3 py-2"
          >
            <p className="text-sm font-semibold text-slate-900">
              {index + 1}. {citationDisplayLabel(citation.citation_label)}
            </p>
            <p className="mt-1 text-xs font-medium uppercase text-slate-500">
              <PlatformIcon platform={citation.platform} size={15} />{" "}
              {platformLabel(citation.platform)} /{" "}
              {sourceTypeLabel(citation.source_type)}
            </p>
            <div className="mt-2">

              <p className="mt-2 whitespace-pre-wrap text-sm leading-6 text-slate-700">
                {citation.text}
              </p>
            </div>
          </li>
        ))}
      </ol>
    </details>
  );
}

function updateLastAssistantMessage(
  messages: ChatMessage[],
  update: {
    appendText?: string;
    citations?: ChatCitation[];
    structuredAnswer?: StructuredAnswerPayload;
  },
): ChatMessage[] {
  const nextMessages = [...messages];

  for (let index = nextMessages.length - 1; index >= 0; index -= 1) {
    const message = nextMessages[index];

    if (message.role !== "assistant") {
      continue;
    }

    nextMessages[index] = {
      ...message,
      content: `${message.content}${update.appendText ?? ""}`,
      citations: update.citations ?? message.citations,
      structuredAnswer: update.structuredAnswer ?? message.structuredAnswer,
    };
    break;
  }

  return nextMessages;
}

function platformLabel(platform: string): string {
  const normalizedPlatform = platform.toLowerCase();

  if (normalizedPlatform === "youtube") {
    return "YouTube";
  }

  if (normalizedPlatform === "instagram") {
    return "Instagram";
  }

  if (normalizedPlatform === "facebook") {
    return "Facebook";
  }

  return platform;
}

function sourceTypeLabel(sourceType: string): string {
  if (sourceType === "metadata") {
    return "Metadata";
  }

  if (sourceType === "description") {
    return "Description/Caption";
  }

  if (sourceType === "hook") {
    return "Hook";
  }

  if (sourceType === "transcript") {
    return "Transcript";
  }

  if (sourceType === "insight") {
    return "Creator Insight Summary";
  }

  return sourceType;
}

function citationDisplayLabel(label: string): string {
  return label.trim().replace(/\s-\s/g, " / ") || "Supporting passage";
}

function chatHistoryMessage(message: StoredChatMessage): ChatMessage {
  return {
    role: message.role === "assistant" ? "assistant" : "user",
    content: message.content,
    citations: message.citations ?? [],
  };
}

function getErrorMessage(error: unknown): string {
  return describeApiError(error, "The Assistant could not complete the request. Review any partial answer before sending another question.");
}

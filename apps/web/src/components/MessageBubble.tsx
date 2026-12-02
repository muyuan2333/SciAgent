import React from 'react';

interface MessageBubbleProps {
  role: 'user' | 'assistant';
  content: React.ReactNode;
  timestamp: string;
  isTyping?: boolean;
}

export function MessageBubble({ role, content, timestamp, isTyping = false }: MessageBubbleProps) {
  const isUser = role === 'user';

  return (
    <div className={`flex gap-3 ${isUser ? 'flex-row-reverse' : ''} group`}>
      {/* 头像 */}
      <div
        className={`flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-xs font-medium text-white ${
          isUser ? 'bg-blue-600' : 'bg-gradient-to-br from-blue-600 to-cyan-500'
        }`}
      >
        {isUser ? 'U' : 'A'}
      </div>

      {/* 消息气泡 */}
      <div className={`flex max-w-[75%] flex-col ${isUser ? 'items-end' : 'items-start'}`}>
        <div
          className={`rounded-2xl px-4 py-2 text-sm shadow-sm ${
            isUser
              ? 'bg-blue-600 text-white'
              : 'bg-white text-slate-800 border border-slate-200'
          }`}
        >
          <div className="break-words whitespace-pre-wrap">{content}</div>
          {isTyping && (
            <div className="mt-2 flex gap-1">
              <div className="h-1.5 w-1.5 animate-bounce rounded-full bg-current" style={{ animationDelay: '0ms' }} />
              <div className="h-1.5 w-1.5 animate-bounce rounded-full bg-current" style={{ animationDelay: '150ms' }} />
              <div className="h-1.5 w-1.5 animate-bounce rounded-full bg-current" style={{ animationDelay: '300ms' }} />
            </div>
          )}
        </div>

        {/* 时间戳 */}
        <div className="mt-1 flex items-center gap-2 text-[10px] text-slate-400">
          <span>{new Date(timestamp).toLocaleString('zh-CN')}</span>
          {!isUser && (
            <span className="rounded-full bg-slate-100 px-1.5 py-0.5 text-[9px] text-slate-500 border border-slate-200">
              SciAgent
            </span>
          )}
        </div>
      </div>
    </div>
  );
}

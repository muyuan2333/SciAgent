import React, { useCallback, useRef, useState } from 'react';

interface FileUploadWidgetProps {
  onFileSelect: (file: File) => void;
  disabled?: boolean;
  maxSizeMB?: number;
}

export function FileUploadWidget({ onFileSelect, disabled = false, maxSizeMB = 10 }: FileUploadWidgetProps) {
  const [isDragging, setIsDragging] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);

  const validateFile = useCallback((file: File) => {
    if (file.size > maxSizeMB * 1024 * 1024) {
      setError(`文件大小不能超过 ${maxSizeMB} MB`);
      return false;
    }
    setError(null);
    return true;
  }, [maxSizeMB]);

  const handleDragOver = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setIsDragging(true);
  }, []);

  const handleDragLeave = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setIsDragging(false);
  }, []);

  const handleDrop = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setIsDragging(false);

    if (disabled) return;

    const file = e.dataTransfer.files[0];
    if (file && validateFile(file)) {
      onFileSelect(file);
    }
  }, [disabled, onFileSelect, validateFile]);

  const handleClick = useCallback(() => {
    if (!disabled && fileInputRef.current) {
      fileInputRef.current.click();
    }
  }, [disabled]);

  const handleFileChange = useCallback((e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (file && validateFile(file)) {
      onFileSelect(file);
    }
    // 重置 input，允许重复选择相同文件
    if (fileInputRef.current) {
      fileInputRef.current.value = '';
    }
  }, [validateFile, onFileSelect]);

  return (
    <div className="w-full">
      <input
        ref={fileInputRef}
        type="file"
        onChange={handleFileChange}
        className="hidden"
        accept=".pdf,.doc,.docx,.txt,.md,.csv,.xls,.xlsx,.json,.yml,.yaml,.py,.js,.ts,.java,.c,.cpp,.h,.php,.swift,.go,.rs,.r,.m,.mm，.sql,.html,.css,.sh"
      />

      <div
        onDragOver={handleDragOver}
        onDragLeave={handleDragLeave}
        onDrop={handleDrop}
        onClick={handleClick}
        className={`
          mt-2 cursor-pointer rounded-xl border-2 border-dashed px-4 py-6 text-center transition-all
          ${disabled ? 'cursor-not-allowed' : 'hover:border-blue-400 hover:bg-blue-50'}
          ${isDragging ? 'border-blue-500 bg-blue-50' : 'border-slate-300'}
          ${error ? 'border-red-300 bg-red-50' : ''}
          ${!error && !isDragging && !disabled ? 'bg-white' : ''}
        `}
      >
        <div className="flex flex-col items-center gap-2">
          <svg
            className={`h-8 w-8 ${error ? 'text-red-500' : isDragging ? 'text-blue-500' : 'text-slate-400'}`}
            fill="none"
            stroke="currentColor"
            viewBox="0 0 24 24"
          >
            <path
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeWidth={2}
              d="M7 16a4 4 0 01-.88-7.903A5 5 0 1115.9 6L16 6a5 5 0 011 9.9M15 13l-3-3m0 0l-3 3m3-3v12"
            />
          </svg>

          <div className="space-y-1">
            <p className="text-sm font-medium text-slate-700">
              {disabled ? '功能不可用' : isDragging ? '松开以上传文件' : '点击或拖拽上传文件'}
            </p>
            <p className="text-xs text-slate-500">
              支持格式：pdf, docx, txt, md, csv, excel, json, py, js, ts, java, c, cpp, php, sql, html, css, sh 等
              {' ('}
              {maxSizeMB} MB 上限)
            </p>
          </div>

          {error && <p className="text-xs text-red-600">{error}</p>}
        </div>
      </div>
    </div>
  );
}

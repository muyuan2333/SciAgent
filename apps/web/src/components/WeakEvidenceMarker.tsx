import React, { useState, useCallback } from 'react';

interface EvidenceStats {
  confidence: number;
  type: string;
  source?: string;
  isWeak: boolean;
  reason?: string;
}

interface EvidenceItem {
  id: string;
  text: string;
  stats: EvidenceStats[];
  isSuppressed: boolean;
}

interface WeakEvidenceMarkerProps {
  evidence: EvidenceItem;
  onIgnore?: (id: string) => void;
}

export function WeakEvidenceMarker({ evidence, onIgnore }: WeakEvidenceMarkerProps) {
  const [isHovered, setIsHovered] = useState(false);

  // 根据证据置信度和类型计算视觉标记样式
  const getMarkerStyle = useCallback((stats: EvidenceStats) => {
    // 弱证据判定：置信度低或类型不匹配
    const isWeak = stats.isWeak || 
                  (stats.confidence < 0.6 && !stats.source) ||
                  (!!stats.reason && stats.reason.includes('insufficient'));

    if (isWeak) {
      // 弱证据 - 显示警告样式
      return {
        isWeak: true,
        badge: '\u26A0',
        style: {
          border: '1px dashed #f59e0b',
          backgroundColor: '#fef3c7',
          position: 'relative' as const,
        } as React.CSSProperties,
      };
    }

    // 强证据 - 显示可靠样式
    return {
      isWeak: false,
      badge: '\u2705',
      style: {
        border: '1px solid #10b981',
        backgroundColor: '#d1fae5',
        position: 'relative' as const,
      } as React.CSSProperties,
    };
  }, []);

  // 处理证据被忽略
  const handleIgnore = useCallback(() => {
    if (onIgnore) {
      onIgnore(evidence.id);
    }
  }, [evidence.id, onIgnore]);

  // 检查是否有弱证据
  const hasWeakEvidence = evidence.stats.some(stat => 
    stat.isWeak || 
    (stat.confidence < 0.6 && !stat.source) ||
    (stat.reason && stat.reason.includes('insufficient'))
  );

  if (evidence.isSuppressed) return null;

  return (
    <div 
      className={`mb-4 space-y-2 ${hasWeakEvidence ? 'animate-pulse' : ''}`}
      onMouseEnter={() => setIsHovered(true)}
      onMouseLeave={() => setIsHovered(false)}
    >
      {/* 证据文本 */}
      <p className="text-base text-slate-800 font-mono bg-white p-3 rounded border border-slate-200 shadow-sm">
        {evidence.text}
      </p>

      {/* 证据统计 */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
        {evidence.stats.map((stat, idx) => {
          const markerStyle = getMarkerStyle(stat);
          
          return (
            <div 
              key={idx}
              className="bg-white p-3 rounded-lg border border-slate-200 shadow-sm"
              style={markerStyle.style}
            >
              <span
                aria-hidden="true"
                style={{
                  position: 'absolute',
                  top: '-8px',
                  right: '6px',
                  fontSize: '13px',
                  lineHeight: 1,
                  color: markerStyle.isWeak ? '#f59e0b' : '#10b981',
                }}
              >
                {markerStyle.badge}
              </span>
              <div className="flex justify-between items-start">
                <div className="space-y-1">
                  <div className="flex items-center space-x-2">
                    <span className="text-xs font-semibold text-slate-700 uppercase tracking-wider">
                      {stat.type}
                    </span>
                    {stat.isWeak && (
                      <span className="px-2 py-0.5 text-xs font-medium text-yellow-700 bg-yellow-100 rounded-full">
                        弱证据
                      </span>
                    )}
                  </div>
                  
                  {stat.source && (
                    <p className="text-xs text-slate-600 font-mono">
                      来源: {stat.source}
                    </p>
                  )}
                  
                  {stat.confidence > 0 && (
                    <p className="text-sm text-slate-700">
                      置信度: {stat.confidence.toFixed(2)}
                    </p>
                  )}
                  
                  {stat.reason && (
                    <p className="text-xs text-slate-500 italic">
                      {stat.reason}
                    </p>
                  )}
                </div>
                
                {isHovered && !stat.isWeak && (
                  <button
                    onClick={handleIgnore}
                    className="text-slate-400 hover:text-slate-600 text-sm"
                    aria-label="标记为弱证据"
                  >
                    ✓
                  </button>
                )}
              </div>
            </div>
          );
        })}
      </div>

      {/* 弱证据提示 */}
      {hasWeakEvidence && (
        <div className="bg-yellow-50 border-l-4 border-orange-500 p-4 rounded">
          <div className="flex">
            <div className="flex-shrink-0">
              <svg 
                className="h-5 w-5 text-orange-500" 
                viewBox="0 0 20 20" 
                fill="currentColor"
              >
                <path 
                  fillRule="evenodd" 
                  d="M8.257 3.099c.765-1.36 2.722-1.36 3.486 0l6.5 11.527a1 1 0 01-.89 1.491h-6.124a1 1 0 01-.89-1.49L8.257 3.099zM10 6a1 1 0 011 1v3a1 1 0 11-2 0V7a1 1 0 011-1z" 
                  clipRule="evenodd" 
                />
              </svg>
            </div>
            <div className="ml-3">
              <p className="text-sm text-orange-700">
                检测到弱证据（置信度低或缺少来源），建议：
              </p>
              <ul className="list-disc list-inside text-sm text-orange-600 mt-1">
                <li>检查来源是否可靠</li>
                <li>补充更多引用文献</li>
                <li>验证数据一致性</li>
                <li>考虑使用其他数据来源</li>
              </ul>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

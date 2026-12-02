import React, { useState, useEffect } from 'react';

interface EvidenceStats {
  confidence: number;
  source: string;
}

interface EvidenceItem {
  id: string;
  text: string;
  stats: EvidenceStats[];
}

interface EvidenceSuppressionModalProps {
  isOpen: boolean;
  evidence: EvidenceItem[];
  onConfirm: (suppressedIds: string[]) => void;
  onDismiss: () => void;
}

export function EvidenceSuppressionModal({ isOpen, evidence, onConfirm, onDismiss }: EvidenceSuppressionModalProps) {
  const [showModal, setShowModal] = useState(isOpen);
  const [selectedEvidence, setSelectedEvidence] = useState<Map<string, boolean>>(new Map());
  const [totalWeakEvidence, setTotalWeakEvidence] = useState(0);

  // 当模态框打开时统计弱证据
  useEffect(() => {
    if (showModal) {
      // 累计统计弱证据数量
      const weakCount = evidence.reduce((acc, item) => {
        const isWeak = item.stats.some(stat => 
          stat.confidence < 0.5 && (!stat.source || stat.source === '' || stat.source.length < 30)
        );
        return acc + (isWeak ? 1 : 0);
      }, 0);
      
      setTotalWeakEvidence(weakCount);

      // 初始化所有证据为未选中的状态
      const initialMap = new Map<string, boolean>();
      evidence.forEach(evidenceItem => {
        initialMap.set(evidenceItem.id, false);
      });
      setSelectedEvidence(initialMap);
    }
  }, [showModal, evidence]);

  // 处理证据选择
  const handleEvidenceSelect = (id: string) => {
    setSelectedEvidence(prev => {
      const newMap = new Map(prev);
      newMap.set(id, !prev.get(id)!);
      return newMap;
    });
  };

  // 全选/取消全选
  const handleSelectAll = () => {
    const allSelected = evidence.every(evidenceItem => selectedEvidence.get(evidenceItem.id)!);
    const newMap = new Map(selectedEvidence);
    evidence.forEach(evidenceItem => {
      newMap.set(evidenceItem.id, !allSelected);
    });
    setSelectedEvidence(newMap);
  };

  // 确认消除
  const handleConfirm = () => {
    const suppressed = Array.from(selectedEvidence.entries())
      .filter(([_, isSelected]) => isSelected)
      .map(([id]) => id);
    
    onConfirm(suppressed);
    setShowModal(false);
    onDismiss();
  };

  // 取消
  const handleCancel = () => {
    setShowModal(false);
    setSelectedEvidence(new Map());
    onDismiss();
  };

  // 计算当前选中的强度
  const getIntensity = (item: EvidenceItem) => {
    const hasWeak = item.stats.some(stat => stat.confidence < 0.5 && (!stat.source || stat.source === '' || stat.source.length < 30));
    if (hasWeak) {
      return 'strong';
    }
    return 'default';
  };

  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50">
      <div className="bg-white rounded-lg p-6 max-w-2xl w-full mx-4 max-h-[80vh] overflow-y-auto">
        {/* 头部 */}
        <div className="flex justify-between items-start mb-4">
          <div>
            <h3 className="text-lg font-semibold text-slate-900">
              统计弱证据
            </h3>
            <p className="text-sm text-slate-500 mt-1">
              系统检测到 {totalWeakEvidence} 个弱证据，可能与当前结论不符
            </p>
          </div>
          <button
            onClick={handleCancel}
            className="text-slate-400 hover:text-slate-600"
          >
            ✕
          </button>
        </div>

        {/* 统计列表 */}
        <div className="space-y-3 mb-6">
          {evidence.map((item, idx) => (
            <div 
              key={idx}
              className={`p-3 rounded-lg border ${
                getIntensity(item) === 'strong' ? 'bg-red-50 border-red-300' : 'bg-white border-slate-200'
              }`}
            >
              <div className="flex items-center space-x-3">
                <input
                  type="checkbox"
                  id={`evidence-${idx}`}
                  checked={selectedEvidence.get(item.id)!}
                  onChange={() => handleEvidenceSelect(item.id)}
                  className="rounded border-slate-300 text-blue-600 focus:ring-blue-500"
                />
                <label htmlFor={`evidence-${idx}`} className="flex-1 cursor-pointer">
                  <div className="flex items-center justify-between">
                    <div>
                      <p className="text-sm font-medium text-slate-900">
                        {item.id.slice(0, 8)}...
                      </p>
                      <p className="text-xs text-slate-500 font-mono truncate">
                        {item.text.slice(0, 80)}...
                      </p>
                    </div>
                    <span className="text-xs font-medium text-red-600 bg-red-100 px-2 py-1 rounded-full">
                      可能弱证据
                    </span>
                  </div>
                </label>
              </div>
            </div>
          ))}
        </div>

        {/* 按钮组 */}
        <div className="flex justify-end space-x-2">
          <button
            onClick={handleCancel}
            className="px-4 py-2 text-sm font-medium text-slate-700 bg-slate-100 hover:bg-slate-200 rounded-lg transition-colors"
          >
            取消
          </button>
          
          <button
            onClick={handleSelectAll}
            className="px-4 py-2 text-sm font-medium text-slate-700 bg-slate-100 hover:bg-slate-200 rounded-lg transition-colors"
          >
            {selectedEvidence.size > 0 && Array.from(selectedEvidence.values()).some(v => v) ? '取消全选' : '全选'}
          </button>
          
          <button
            onClick={handleConfirm}
            className="px-4 py-2 text-sm font-medium text-white bg-red-500 hover:bg-red-600 rounded-lg transition-colors"
          >
            消除此证据
          </button>
        </div>
      </div>
    </div>
  );
}

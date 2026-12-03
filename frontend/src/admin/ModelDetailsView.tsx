import React, { useEffect, useState } from 'react';
import { Activity, Cpu } from 'lucide-react';
import { useNavigate } from 'react-router-dom';
import { ModelManagerView } from './ModelManagerView';
import { VerificationTraceView } from './VerificationTraceView';

interface ModelDetailsViewProps {
  initialTab?: 'MODELS' | 'TRACE';
}

export const ModelDetailsView: React.FC<ModelDetailsViewProps> = ({ initialTab = 'MODELS' }) => {
  const navigate = useNavigate();
  const [activeTab, setActiveTab] = useState<'MODELS' | 'TRACE'>(initialTab);

  useEffect(() => {
    setActiveTab(initialTab);
  }, [initialTab]);

  const handleSelectTab = (tab: 'MODELS' | 'TRACE') => {
    setActiveTab(tab);
    navigate(tab === 'TRACE' ? '/admin/model-details?tab=trace' : '/admin/model-details', { replace: true });
  };

  return (
    <div className="space-y-6 animate-fade-in">
      <div className="inline-flex flex-wrap gap-2 p-1.5 bg-white dark:bg-[#131B2E] border border-slate-200 dark:border-slate-800 rounded-2xl shadow-sm">
        <button
          type="button"
          onClick={() => handleSelectTab('MODELS')}
          className={`inline-flex items-center gap-2 px-4 py-2 rounded-xl text-xs font-semibold transition-all ${
            activeTab === 'MODELS'
              ? 'bg-emerald-600 text-white shadow-sm shadow-emerald-600/20'
              : 'text-slate-600 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800/70'
          }`}
        >
          <Cpu className="w-4 h-4" />
          <span>AI Models & Stats</span>
        </button>
        <button
          type="button"
          onClick={() => handleSelectTab('TRACE')}
          className={`inline-flex items-center gap-2 px-4 py-2 rounded-xl text-xs font-semibold transition-all ${
            activeTab === 'TRACE'
              ? 'bg-emerald-600 text-white shadow-sm shadow-emerald-600/20'
              : 'text-slate-600 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800/70'
          }`}
        >
          <Activity className="w-4 h-4" />
          <span>Trace & Rules</span>
        </button>
      </div>

      {activeTab === 'MODELS' ? <ModelManagerView /> : <VerificationTraceView />}
    </div>
  );
};

export default ModelDetailsView;

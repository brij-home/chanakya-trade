import { cleanMojibake } from '../../../utils/cleanText'

/**
 * CouncilIntelligenceDeck — Extracted dynamic Council Consensus & 13 Personas
 * deep-dive panel from TerminalView.
 */
export default function CouncilIntelligenceDeck({
  intelligenceMode,
  setIntelligenceMode,
  activeCouncilObj,
  activePersonaObj,
  selectedSymbol,
  MASTER_COUNCILS,
  MASTER_PERSONAS,
  selectedCouncil,
  setSelectedCouncil,
  selectedPersona,
  setSelectedPersona,
  backendCouncilMap,
  backendPersonaMap,
  sendDraft,
}) {
  return (
    <div className="bg-panel border border-border/80 rounded-2xl p-4 shadow-sm relative space-y-3.5">
      {/* View Mode Pill Switcher */}
      <div className="flex items-center justify-between border-b border-border/50 pb-2.5">
        <div className="flex items-center gap-2">
          <span className="text-amber text-base">
            {intelligenceMode === 'councils' ? cleanMojibake(activeCouncilObj.icon) : cleanMojibake(activePersonaObj.icon)}
          </span>
          <div>
            <h3 className="text-sm font-bold text-text flex items-center gap-2">
              <span>
                {intelligenceMode === 'councils'
                  ? `${cleanMojibake(activeCouncilObj.name)} Consensus`
                  : `${cleanMojibake(activePersonaObj.name)} Framework`}
              </span>
              <span className="text-[10px] px-2 py-0.5 rounded-full bg-surface border border-border text-amber font-mono font-bold">
                {selectedSymbol}
              </span>
            </h3>
            <span className="text-[11px] text-muted">
              {intelligenceMode === 'councils'
                ? `${activeCouncilObj.members.length} Specialist Minds Polled`
                : cleanMojibake(activePersonaObj.title)}
            </span>
          </div>
        </div>

        {/* Mode Switch Pills */}
        <div className="flex items-center bg-surface rounded-xl p-0.5 border border-border/60 text-xs">
          <button
            onClick={() => setIntelligenceMode('councils')}
            className={`px-3 py-1 rounded-lg font-bold transition-all cursor-pointer ${
              intelligenceMode === 'councils' ? 'bg-amber text-black shadow-xs' : 'text-muted hover:text-text'
            }`}
          >
            Councils View
          </button>
          <button
            onClick={() => setIntelligenceMode('personas')}
            className={`px-3 py-1 rounded-lg font-bold transition-all cursor-pointer ${
              intelligenceMode === 'personas' ? 'bg-amber text-black shadow-xs' : 'text-muted hover:text-text'
            }`}
          >
            13 Personas View
          </button>
        </div>
      </div>

      {/* MODE A: COUNCIL ENSEMBLE CONSENSUS VIEW */}
      {intelligenceMode === 'councils' && (
        <div className="space-y-3 animate-fade-slide">
          {/* Council Switcher Tabs */}
          <div className="flex items-center gap-1.5 overflow-x-auto pb-1 scrollbar-none">
            {MASTER_COUNCILS.map((c) => {
              const isSelected = selectedCouncil === c.id
              const dynC = backendCouncilMap[c.id]
              const cScore = dynC ? dynC.score : c.score
              return (
                <button
                  key={c.id}
                  onClick={() => setSelectedCouncil(c.id)}
                  className={`flex items-center gap-1.5 px-3 py-1.5 rounded-xl text-xs font-semibold transition-all cursor-pointer border shrink-0 ${
                    isSelected
                      ? 'bg-amber text-black font-bold shadow-xs border-amber'
                      : 'bg-surface/60 border-border/60 text-muted hover:text-text hover:bg-surface'
                  }`}
                >
                  <span>{cleanMojibake(c.icon)}</span>
                  <span>{cleanMojibake(c.name)}</span>
                  <span className="text-[10px] font-mono px-1 py-0.2 rounded bg-black/20 text-current font-bold">
                    {cScore != null ? cScore : '—'}
                  </span>
                </button>
              )
            })}
          </div>

          {/* Active Council Banner */}
          <div className="bg-surface/90 border border-border/70 rounded-xl p-3.5 space-y-2.5 shadow-xs">
            <div className="flex items-center justify-between">
              <div>
                <span className="text-xs font-bold text-text block flex items-center gap-1.5">
                  <span>{cleanMojibake(activeCouncilObj.icon)}</span>
                  <span>{cleanMojibake(activeCouncilObj.name)} Consensus</span>
                </span>
                <span className="text-[11px] text-muted">{cleanMojibake(activeCouncilObj.desc)}</span>
              </div>
              <div className="text-right flex flex-col items-end gap-1">
                <span
                  className={`px-2.5 py-0.5 rounded-lg text-xs font-extrabold block border ${
                    (activeCouncilObj.verdict || '').includes('BULL') || (activeCouncilObj.verdict || '').includes('BUY')
                      ? 'bg-emerald-500/15 border-emerald-500/30 text-emerald-400'
                      : (activeCouncilObj.verdict || '').includes('BEAR') || (activeCouncilObj.verdict || '').includes('CAUTION')
                        ? 'bg-rose-500/15 border-rose-500/30 text-rose-400'
                        : 'bg-amber/15 border-amber/30 text-amber'
                  }`}
                >
                  {activeCouncilObj.verdict || 'AWAITING DEBATE'}
                </span>
                <span className="text-[10px] text-amber font-mono font-bold">
                  {activeCouncilObj.score != null ? `Conviction: ${activeCouncilObj.score}/100` : 'Conviction: —'}
                </span>
              </div>
            </div>

            {/* Conviction Progress Meter */}
            <div className="space-y-1 pt-0.5">
              <div className="flex justify-between items-center text-[10px] font-mono text-muted">
                <span>Quantitative Confluence Edge</span>
                <span className="font-bold font-mono text-text">
                  {activeCouncilObj.score != null ? `${activeCouncilObj.score}%` : '—'}
                </span>
              </div>
              <div className="w-full h-2 rounded-full overflow-hidden" style={{ background: 'var(--color-elevated)' }}>
                <div
                  className="h-full rounded-full transition-all duration-700 ease-out"
                  style={{
                    width:
                      activeCouncilObj.score != null
                        ? `${Math.min(100, Math.max(5, activeCouncilObj.score))}%`
                        : '0%',
                    background:
                      (activeCouncilObj.verdict || '').includes('BULL') || (activeCouncilObj.verdict || '').includes('BUY')
                        ? 'linear-gradient(90deg, rgba(0,214,143,0.3), var(--color-emerald))'
                        : (activeCouncilObj.verdict || '').includes('BEAR') || (activeCouncilObj.verdict || '').includes('CAUTION')
                          ? 'linear-gradient(90deg, rgba(255,79,123,0.3), var(--color-rose))'
                          : 'linear-gradient(90deg, rgba(245,166,35,0.3), var(--color-gold))',
                    boxShadow: activeCouncilObj.score != null ? '0 0 8px rgba(245,166,35,0.35)' : 'none',
                  }}
                />
              </div>
            </div>

            <div className="text-xs text-text/90 leading-relaxed font-ui border-t border-border/40 pt-2 bg-elevated/40 rounded-lg p-2">
              <p className="line-clamp-3 hover:line-clamp-none transition-all">{cleanMojibake(activeCouncilObj.thesis)}</p>
            </div>
          </div>

          {/* Specialist Members Polled Grid */}
          <div className="space-y-1.5">
            <span className="text-[10px] uppercase font-bold text-muted tracking-wider block">
              Specialist Member Signals &amp; Confluence ({activeCouncilObj.members.length})
            </span>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
              {activeCouncilObj.members.map((memId) => {
                const member = MASTER_PERSONAS.find((p) => p.id === memId)
                if (!member) return null
                const dynMem = backendPersonaMap[memId]
                const memVerdict = dynMem?.verdict || member.verdict || 'AWAITING DEBATE'
                const memRule = dynMem?.checklist?.[0] || dynMem?.key_metric || member.checklist?.[0] || member.key_metric
                const isBull =
                  memVerdict.includes('BUY') ||
                  memVerdict.includes('PASS') ||
                  memVerdict.includes('LEADER') ||
                  memVerdict.includes('STRENGTH') ||
                  memVerdict.includes('COMPOUNDER')
                const isBear =
                  memVerdict.includes('SELL') ||
                  memVerdict.includes('CAUTION') ||
                  memVerdict.includes('RISK') ||
                  memVerdict.includes('FLAG') ||
                  memVerdict.includes('BELOW') ||
                  memVerdict.includes('BREAKDOWN')
                return (
                  <div
                    key={memId}
                    onClick={() => {
                      setSelectedPersona(memId)
                      setIntelligenceMode('personas')
                    }}
                    className="p-2.5 rounded-xl bg-surface/70 border border-border/60 hover:border-amber/50 transition-all cursor-pointer space-y-1.5 group"
                  >
                    <div className="flex items-center justify-between">
                      <div className="flex items-center gap-1.5">
                        <span className="text-sm">{member.icon}</span>
                        <span className="font-bold text-xs text-text group-hover:text-amber transition-colors">
                          {cleanMojibake(member.name)}
                        </span>
                      </div>
                      <span
                        className={`text-[10px] font-bold px-1.5 py-0.2 rounded ${
                          isBull
                            ? 'text-emerald-400 bg-emerald-500/10 border border-emerald-500/30'
                            : isBear
                              ? 'text-rose-400 bg-rose-500/10 border border-rose-500/30'
                              : 'text-amber bg-amber/10 border border-amber/30'
                        }`}
                      >
                        {cleanMojibake(memVerdict)}
                      </span>
                    </div>
                    <p className="text-[10px] text-muted leading-tight truncate">• {cleanMojibake(memRule)}</p>
                  </div>
                )
              })}
            </div>
          </div>

          {/* Council Action Footer */}
          <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-border/40">
            <button
              onClick={() => sendDraft(`spreads ${selectedSymbol} BULL_CALL_SPREAD`)}
              className="px-3 py-1.5 rounded-xl bg-cyan-500/15 hover:bg-cyan-500/25 border border-cyan-500/30 text-cyan-400 text-xs font-bold transition-all cursor-pointer"
            >
              Defined-Risk Spreads
            </button>
            <div className="flex items-center gap-2">
              <button
                onClick={() => sendDraft(`council ${selectedCouncil} ${selectedSymbol}`)}
                className="px-3 py-1.5 rounded-xl bg-amber/15 hover:bg-amber/25 border border-amber/40 text-amber text-xs font-bold transition-all cursor-pointer shadow-xs"
              >
                Run Deep Council Debate →
              </button>
            </div>
          </div>
        </div>
      )}

      {/* MODE B: 13 SPECIALIST PERSONAS DEEP DIVE VIEW */}
      {intelligenceMode === 'personas' && (
        <div className="space-y-3 animate-fade-slide">
          {/* 13 Personas Scrolling Carousel Tab Bar */}
          <div className="flex items-center gap-1.5 overflow-x-auto pb-1 scrollbar-none">
            {MASTER_PERSONAS.map((p) => {
              const isSelected = selectedPersona === p.id
              const dynP = backendPersonaMap[p.id]
              const pConf = dynP ? dynP.confidence : p.confidence
              return (
                <button
                  key={p.id}
                  onClick={() => setSelectedPersona(p.id)}
                  className={`flex items-center gap-1.5 px-2.5 py-1.5 rounded-xl text-xs font-semibold transition-all cursor-pointer border shrink-0 ${
                    isSelected
                      ? 'bg-emerald-500 text-black font-bold shadow-xs border-emerald-500'
                      : 'bg-surface/60 border-border/60 text-muted hover:text-text hover:bg-surface'
                  }`}
                >
                  <span>{p.icon}</span>
                  <span>{p.name}</span>
                  <span className="text-[10px] font-mono px-1 py-0.2 rounded bg-black/20 text-current font-bold">
                    {pConf != null ? `${pConf}%` : '—'}
                  </span>
                </button>
              )
            })}
          </div>

          {/* Active Persona Header & Verdict */}
          <div className="bg-surface/90 border border-border/70 rounded-xl p-3.5 space-y-2.5">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2.5">
                <div className="w-9 h-9 rounded-xl bg-emerald-500/15 border border-emerald-500/40 flex items-center justify-center text-lg">
                  {activePersonaObj.icon}
                </div>
                <div>
                  <h4 className="text-sm font-bold text-text flex items-center gap-2">
                    <span>{activePersonaObj.name}</span>
                    <span className="text-[10px] px-2 py-0.2 rounded-md bg-surface border border-border text-muted font-mono">
                      {activePersonaObj.horizon}
                    </span>
                  </h4>
                  <span className="text-[11px] text-muted">{activePersonaObj.title}</span>
                </div>
              </div>

              <div className="text-right">
                <span
                  className={`px-2.5 py-0.5 rounded-lg text-xs font-extrabold block border ${
                    (activePersonaObj.verdict || '').includes('BUY') ||
                    (activePersonaObj.verdict || '').includes('PASS') ||
                    (activePersonaObj.verdict || '').includes('LEADER') ||
                    (activePersonaObj.verdict || '').includes('COMPOUNDER')
                      ? 'bg-emerald-500/15 border-emerald-500/30 text-emerald-400'
                      : (activePersonaObj.verdict || '').includes('SELL') ||
                          (activePersonaObj.verdict || '').includes('CAUTION') ||
                          (activePersonaObj.verdict || '').includes('RISK') ||
                          (activePersonaObj.verdict || '').includes('BELOW') ||
                          (activePersonaObj.verdict || '').includes('BREAKDOWN')
                        ? 'bg-rose-500/15 border-rose-500/30 text-rose-400'
                        : 'bg-amber/15 border-amber/30 text-amber'
                  }`}
                >
                  {activePersonaObj.verdict || 'AWAITING DEBATE'}
                </span>
                <span className="text-[10px] text-amber font-mono font-bold">
                  {activePersonaObj.confidence != null ? `${activePersonaObj.confidence}% Conviction` : 'Conviction: —'}
                </span>
              </div>
            </div>

            <p className="text-xs text-text leading-relaxed font-ui border-t border-border/40 pt-2">
              {cleanMojibake(activePersonaObj.thesis)}
            </p>

            <div className="flex flex-wrap items-center justify-between gap-2 pt-1 text-[11px] font-mono border-t border-border/40">
              <span className="text-emerald-400 font-semibold">{cleanMojibake(activePersonaObj.key_metric)}</span>
              <span className="text-muted italic text-[10px]">&quot;{cleanMojibake(activePersonaObj.quote)}&quot;</span>
            </div>
          </div>

          {/* Checklist Verification & Evaluated Dimension Metrics */}
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
            <div className="p-3 rounded-xl bg-surface/70 border border-border/60 space-y-1.5">
              <span className="text-[10px] uppercase font-bold text-muted tracking-wider block">
                Verified Technical &amp; Fundamental Rules:
              </span>
              {activePersonaObj.checklist && activePersonaObj.checklist.length > 0 ? (
                activePersonaObj.checklist.map((rule, idx) => (
                  <div key={idx} className="flex items-start gap-1.5 text-xs text-text/90 font-ui leading-tight">
                    <span className="text-emerald-400 font-bold">✓</span>
                    <span>{cleanMojibake(rule)}</span>
                  </div>
                ))
              ) : (
                <span className="text-[10px] text-muted font-mono block py-2">
                  Rule verification checklist pending multi-agent debate.
                </span>
              )}
            </div>

            <div className="p-3 rounded-xl bg-surface/70 border border-border/60 space-y-1.5">
              <span className="text-[10px] uppercase font-bold text-muted tracking-wider block">
                Evaluated Quant Scores:
              </span>
              {activePersonaObj.metrics && Object.keys(activePersonaObj.metrics).length > 0 ? (
                <div className="grid grid-cols-2 gap-1.5">
                  {Object.entries(activePersonaObj.metrics).map(([k, v]) => (
                    <div key={k} className="p-2 rounded-lg bg-elevated/70 border border-border/50 text-[11px] font-mono">
                      <span className="text-muted text-[10px] block truncate">{k}</span>
                      <span className="font-bold text-text">{v}</span>
                    </div>
                  ))}
                </div>
              ) : (
                <span className="text-[10px] text-muted font-mono block py-2">
                  Quant metrics matrix pending multi-agent evaluation.
                </span>
              )}
            </div>
          </div>

          {/* Persona Action Footer */}
          <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-border/40">
            <button
              onClick={() => sendDraft(`structure ${selectedSymbol}`)}
              className="px-2.5 py-1.5 rounded-xl bg-surface hover:bg-elevated border border-border/60 text-xs text-text font-ui transition-all cursor-pointer"
            >
              SMC Structure
            </button>
            <button
              onClick={() => sendDraft(`persona ${activePersonaObj.id} ${selectedSymbol}`)}
              className="px-3.5 py-1.5 rounded-xl bg-emerald-500 hover:bg-emerald-400 text-black font-bold text-xs transition-all cursor-pointer shadow-md"
            >
              Consult {activePersonaObj.name} in Chat →
            </button>
          </div>
        </div>
      )}
    </div>
  )
}

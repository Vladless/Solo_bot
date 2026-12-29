"use client";

import { useRef, useState } from "react";
import { TariffSubgroupTabs } from "@/components/constructor/blockContent/TariffSubgroupTabs";
import { useTariffSubgroups, type TariffSubgroupOptions } from "@/components/constructor/blockContent/tariffSubgroups";
import type { WebTariffPublic } from "@/components/constructor/blockContent/tariffTypes";
import { hexToRgba } from "@/components/constructor/utils";
import { formatPricePerDayValue } from "@/components/constructor/blockContent/tariffUtils";
import { btnGhost, btnRed, pickContrast, type DefaultTheme } from "../defaultTheme";
import { tariffDetails } from "./tariffDetails";

export function useTariffCarousel(tariffs: WebTariffPublic[], enabled: boolean, options: TariffSubgroupOptions) {
  const groups = useTariffSubgroups(tariffs, options);
  const [shownId, setShownId] = useState<number | null>(null);
  const selectGroup = (key: string) => {
    if (key !== groups.active || !key) setShownId(null);
    groups.setActive(key);
  };
  return { enabled, groups, shownId, setShownId, selectGroup };
}

export function TariffGroups({ t, position, resetPage }: {
  t: DefaultTheme;
  position: ReturnType<typeof useTariffCarousel>;
  resetPage: () => void;
}) {
  const { groups } = position;
  const first = groups.tariffs[0];
  const description = groups.mode !== "all" && first?.subgroup_title &&
    groups.tariffs.every(item => item.group_code === first.group_code && item.subgroup_title === first.subgroup_title)
    ? first.subgroup_description?.trim() : "";
  return (
    <>
      {groups.showTabs && (position.enabled ? (
        <div className="scrollbar-hide" style={{ display: "flex", flexShrink: 0, overflowX: "auto", gap: 4, padding: 4, borderRadius: t.radius.sm, background: hexToRgba(t.ink, 0.055) }}>
          {groups.tabs.map(tab => {
            const active = tab.key === groups.active;
            return (
              <button key={tab.key} type="button" aria-pressed={active}
                onClick={event => {
                  position.selectGroup(tab.key);
                  event.currentTarget.scrollIntoView?.({ block: "nearest", inline: "nearest" });
                }}
                style={{ flex: "1 0 auto", fontFamily: "inherit", fontSize: t.px(13), fontWeight: active ? 700 : 500,
                  background: active ? t.panel : "transparent", color: active ? t.ink : t.inkDim,
                  border: 0, padding: "0 12px", minHeight: 36, borderRadius: Math.max(6, t.radius.sm - 3),
                  boxShadow: active ? "0 2px 6px #0002" : "none", cursor: "pointer", whiteSpace: "nowrap" }}>
                {tab.label}
              </button>
            );
          })}
        </div>
      ) : (
        <TariffSubgroupTabs
          tabs={groups.tabs}
          active={groups.active}
          onSelect={key => { position.selectGroup(key); resetPage(); }}
          accent={t.accent}
          activeTextColor={pickContrast(t.accent)}
          textColor={t.ink}
          borderColor={t.line}
          style={{ flexShrink: 0, flexWrap: "nowrap", overflowX: "auto", whiteSpace: "nowrap", paddingBlock: 2 }}
        />
      ))}
      {description && (
        <div style={{ color: t.inkDim, fontSize: t.font.sm, lineHeight: 1.45, textAlign: position.enabled ? "center" : "start", whiteSpace: "pre-line", overflowWrap: "anywhere", flexShrink: 0 }}>
          {description}
        </div>
      )}
    </>
  );
}

function durationTitle(days: number) {
  const months = days % 30 === 0;
  const years = days % 365 === 0;
  const count = years ? days / 365 : months ? days / 30 : days;
  const forms = years ? ["год", "года", "лет"] : months ? ["месяц", "месяца", "месяцев"] : ["день", "дня", "дней"];
  const digit = count % 10;
  const form = count % 100 >= 11 && count % 100 <= 14 ? 2 : digit === 1 ? 0 : digit >= 2 && digit <= 4 ? 1 : 2;
  return count + " " + forms[form];
}

function TariffWaves({ color }: { color: string }) {
  return (
    <svg aria-hidden viewBox="0 0 350 96" preserveAspectRatio="none" fill="none"
      style={{ position: "absolute", bottom: 0, left: 0, width: "100%", height: 96, pointerEvents: "none" }}>
      {Array.from({ length: 22 }, (_, i) => (
        <path key={i} stroke={color} strokeWidth={0.85} opacity={0.52 - i * 0.017}
          d={`M-8 ${8 + i * 3.8} C62 ${10 + i * 1.3} 75 ${96 + i * 1.5} 172 ${80 + i * 1.6} S279 ${7 + i * 5} 360 ${19 + i * 2.4}`} />
      ))}
    </svg>
  );
}

type Props = {
  t: DefaultTheme;
  position: ReturnType<typeof useTariffCarousel>;
  currentId: number | null;
  currentLabel: string;
  actionLabel: string;
  perDayLabel: string;
  onPick: (id: number) => void;
};

export function TariffCarousel({ t, position, currentId, currentLabel, actionLabel, perDayLabel, onPick }: Props) {
  const { groups, shownId, setShownId } = position;
  const card = useRef<HTMLDivElement>(null);
  const start = useRef<{ x: number; y: number } | null>(null);
  const items = groups.tariffs;
  const index = Math.max(0, items.findIndex(item => item.id === shownId));
  const tr = items[index];
  if (!tr) return null;
  const current = tr.id === currentId;
  const { pricePerDay, devicesText, trafficText, isCfg } = tariffDetails(tr);
  const move = (delta: number) => {
    const next = items[index + delta];
    if (!next) return;
    setShownId(next.id);
    if (card.current?.animate && !window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      card.current.animate(
        [{ transform: `translateX(${delta * 16}px)`, opacity: 0.65 }, { transform: "translateX(0)", opacity: 1 }],
        { duration: 180, easing: "ease-out" },
      );
    }
  };
  const arrow = (delta: number) => {
    const disabled = !items[index + delta];
    return (
      <button
        type="button"
        aria-label={delta < 0 ? "Предыдущий тариф" : "Следующий тариф"}
        disabled={disabled}
        onClick={() => move(delta)}
        style={{ ...btnGhost(t), width: 40, flexShrink: 0, minHeight: 40, padding: 0, border: 0, borderRadius: 22, background: hexToRgba(t.ink, 0.09), opacity: disabled ? 0.35 : 1, cursor: disabled ? "default" : "pointer" }}
      >
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
          <path d={delta < 0 ? "M15 5l-7 7 7 7" : "M9 5l7 7-7 7"} />
        </svg>
      </button>
    );
  };

  const period = tr.duration_days > 0 ? durationTitle(tr.duration_days) : "";
  const title = period && groups.showTabs && tr.name.trim() === groups.active ? period : tr.name;
  const note = period && title !== period ? period + " · " : "";
  return (
    <div style={{ display: "flex", flexDirection: "column", flex: "1 0 auto", gap: t.px(16), justifyContent: "center" }}>
      <div
        style={{ position: "relative", isolation: "isolate", overflow: "hidden", borderRadius: t.radius.md,
          background: `radial-gradient(ellipse at 50% 115%, ${hexToRgba(t.accent, 0.24)}, transparent 70%), linear-gradient(115deg, ${hexToRgba(t.accent, 0.11)}, ${hexToRgba(t.ink, 0.035)})`,
          display: "flex", alignItems: "center", padding: "12px", minHeight: t.px(202), flex: "1 0 auto",
          touchAction: "pan-y pinch-zoom", boxSizing: "border-box" }}
          onTouchStart={event => {
            const touch = event.touches[0];
            start.current = event.touches.length === 1 ? { x: touch.clientX, y: touch.clientY } : null;
          }}
          onTouchCancel={() => { start.current = null; }}
          onTouchEnd={event => {
            const origin = start.current;
            start.current = null;
            if (!origin || event.touches.length) return;
            const touch = event.changedTouches[0];
            const dx = touch.clientX - origin.x;
            if (Math.abs(dx) >= 40 && Math.abs(dx) > Math.abs(touch.clientY - origin.y) * 1.4) {
              if (event.cancelable) event.preventDefault();
              move(dx < 0 ? 1 : -1);
            }
          }}
        >
        <TariffWaves color={t.accent} />
        {items.length > 1 && arrow(-1)}
        <div ref={card} aria-live="polite" aria-atomic="true"
          style={{ position: "relative", flex: 1, minWidth: 0, display: "grid", gap: 8, color: t.ink, textAlign: "center", overflowWrap: "anywhere", padding: "8px 0 34px" }}>
          <strong style={{ fontSize: t.px(17), fontWeight: 600 }}>{title}</strong>
          <strong style={{ fontSize: `clamp(${t.px(24)}px, 10vw, ${t.px(44)}px)`, lineHeight: 1.1, letterSpacing: "-0.045em" }}>
            {isCfg && <span style={{ fontSize: t.font.md }}>от </span>}{tr.price_rub.toLocaleString("ru-RU")} ₽
          </strong>
          {period && <span style={{ fontSize: t.px(13), color: t.inkDim }}>{note}≈ {formatPricePerDayValue(pricePerDay)} ₽ {perDayLabel}</span>}
        </div>
        {items.length > 1 && arrow(1)}
        {items.length > 1 && (
          <div aria-label={`Тариф ${index + 1} из ${items.length}`} style={{ position: "absolute", bottom: 20, left: "50%", transform: "translateX(-50%)", display: "flex", gap: 5 }}>
            {items.length <= 9 ? items.map((item, i) => (
              <span key={item.id} style={{ width: i === index ? 17 : 5, height: 5, borderRadius: 4, background: i === index ? t.accent : hexToRgba(t.ink, 0.28) }} />
            )) : <span style={{ fontSize: t.font.xs }}>{index + 1} / {items.length}</span>}
          </div>
        )}
      </div>
      <div style={{ display: "flex", justifyContent: "space-evenly", alignItems: "center", flexWrap: "wrap", gap: 8, fontSize: t.px(14), fontWeight: 500 }}>
        <span style={{ display: "inline-flex", alignItems: "center", gap: 7 }}>
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" aria-hidden>
            <path d="M10 17H4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v1M6 20h4m-2-3v3" />
            <rect x="13" y="9" width="9" height="13" rx="2" /><path d="M17 19h1" />
          </svg>
          {devicesText}
        </span>
        <span style={{ display: "inline-flex", alignItems: "center", gap: 7 }}>
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden>
            <circle cx="12" cy="12" r="9.5" /><ellipse cx="12" cy="12" rx="4" ry="9.5" /><path d="M2.5 12h19" />
          </svg>
          {trafficText === "∞" ? "Безлимит" : trafficText}
        </span>
      </div>
      <button type="button" disabled={current} onClick={() => onPick(tr.id)}
        style={{ ...btnRed(t), minHeight: 48, borderRadius: t.radius.sm, padding: "8px 10px", whiteSpace: "normal", ...(current ? { background: t.innerBg, color: t.inkDim, cursor: "default" } : {}) }}>
        {current ? currentLabel : actionLabel}
      </button>
    </div>
  );
}

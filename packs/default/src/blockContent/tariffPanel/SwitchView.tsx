"use client";

import { tariffDetails } from "./tariffDetails";
import { TariffCarousel, TariffGroups, type useTariffCarousel } from "./TariffCarousel";
import type { WebTariffPublic } from "@/components/constructor/blockContent/tariffTypes";
import { useDefaultTheme, linkBtn } from "..";
import { hexToRgba } from "@/components/constructor/utils";
import { DefaultOptionCard, DefaultOptionSlots, OPTION_CARD_HEIGHT } from "../layout";
import { DefaultOptionRow, OPTION_ROW_HEIGHT } from "../DefaultOptionRow";
import { DefaultPageDots, useAutoPagedItems } from "../DefaultPagination";
import { MONO_ICON_PATHS } from "@/lib/cabinet-sidebar-icons";
import { formatPeriod, formatPricePerDayValue } from "@/components/constructor/blockContent/tariffUtils";

type DefaultTheme = ReturnType<typeof useDefaultTheme>;
type PagedItems = ReturnType<typeof useAutoPagedItems<WebTariffPublic>>;

/** Экран смены тарифа: список доступных тарифов карточками или строками. */
export function SwitchView({
  t,
  activeKey,
  isPreview,
  carousel,
  selectionTitle,
  switchSortedTariffs,
  switchTariffsList,
  switchListLoading,
  switchLoadedFade,
  switchCompact,
  listCols,
  cardCols,
  pageFlipRef,
  pageItems,
  perPage,
  page,
  totalPages,
  setPage,
  switchHoverId,
  setSwitchHoverId,
  setSwitchGrid,
  switchTariffPageLabel,
  switchTariffBackLabel,
  switchTariffEmptyText,
  switchTariffCurrentBadge,
  switchTariffSelectLabel,
  switchTariffUpgradeLabel,
  switchTariffPerDayLabel,
  closeSwitch,
  onPickTariff,
}: {
  t: DefaultTheme;
  activeKey: { tariff_id?: number | null } | null | undefined;
  isPreview: boolean;
  selectionTitle: string;
  carousel: ReturnType<typeof useTariffCarousel>;
  switchSortedTariffs: WebTariffPublic[];
  switchTariffsList: WebTariffPublic[] | undefined;
  switchListLoading: boolean;
  switchLoadedFade: string | undefined;
  switchCompact: boolean;
  listCols: number;
  cardCols: number;
  pageFlipRef: PagedItems["flipRef"];
  pageItems: WebTariffPublic[];
  perPage: number;
  page: number;
  totalPages: number;
  setPage: (page: number) => void;
  switchHoverId: number | null;
  setSwitchHoverId: (id: number | null) => void;
  setSwitchGrid: (node: HTMLDivElement | null) => void;
  switchTariffPageLabel: string;
  switchTariffBackLabel: string;
  switchTariffEmptyText: string;
  switchTariffCurrentBadge: string;
  switchTariffSelectLabel: string;
  switchTariffUpgradeLabel: string;
  switchTariffPerDayLabel: string;
  closeSwitch: () => void;
  onPickTariff: (tariffId: number) => void;
}) {
  const subIcon = (size: number) => (
    <svg width={size} height={size} viewBox="0 0 16 16" fill="none" stroke={t.accent} strokeWidth={1.4} strokeLinecap="round" strokeLinejoin="round" aria-hidden>
      {MONO_ICON_PATHS.key}
    </svg>
  );
    const sorted = switchSortedTariffs;
    const currentTariffId = activeKey?.tariff_id ?? null;
    return (
      <div style={{ display: "flex", flexDirection: "column", gap: t.space.md, flex: "1 1 auto", minHeight: 0, overflowY: "auto" }}>
        {carousel.enabled ? (
          <div style={{ display: "grid", gridTemplateColumns: "40px 1fr 40px", alignItems: "center", flexShrink: 0 }}>
            <button type="button" aria-label={switchTariffBackLabel} onClick={closeSwitch}
              style={{ ...linkBtn(t), color: t.ink, display: "grid", placeItems: "center", padding: 0, width: 40, height: 40, borderRadius: "50%", background: hexToRgba(t.ink, 0.06) }}>
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
                <path d="M20 12H4m7-7-7 7 7 7" />
              </svg>
            </button>
            <b style={{ textAlign: "center", fontSize: t.px(18), lineHeight: 1.2, overflowWrap: "anywhere" }}>{selectionTitle}</b>
          </div>
        ) : (
        <button
          type="button"
          onClick={closeSwitch}
          style={{
            ...linkBtn(t),
            color: t.ink,
            fontSize: t.font.md,
            fontWeight: t.weight.bold,
            display: "inline-flex",
            alignItems: "center",
            gap: 6,
            padding: "9px 16px",
            borderRadius: t.radius.sm,
            background: hexToRgba(t.ink, 0.06),
            alignSelf: "flex-start",
            cursor: "pointer",
          }}
        >
          {switchTariffBackLabel}
        </button>
        )}
        <TariffGroups t={t} position={carousel} resetPage={() => setPage(0)} />
        {!isPreview && switchListLoading && !switchTariffsList ? (
          <div style={{ color: t.inkDim, fontSize: t.font.sm }}>Загрузка...</div>
        ) : sorted.length === 0 ? (
          <div className={switchLoadedFade} style={{ color: t.inkDim, fontSize: t.font.sm }}>{switchTariffEmptyText}</div>
        ) : carousel.enabled ? (
          <TariffCarousel
            t={t}
            position={carousel}
            currentId={currentTariffId}
            currentLabel={switchTariffCurrentBadge}
            actionLabel={currentTariffId == null ? switchTariffSelectLabel : switchTariffUpgradeLabel}
            perDayLabel={switchTariffPerDayLabel}
            onPick={onPickTariff}
          />
        ) : (
          <div
            className={switchLoadedFade ? `scrollbar-hide ${switchLoadedFade}` : "scrollbar-hide"}
            ref={setSwitchGrid}
            style={{ minHeight: 0, flex: "1 1 auto", overflow: "visible", padding: "4px 3px", display: "flex", flexDirection: "column" }}
          >
            <div
              ref={pageFlipRef}
              style={
                switchCompact
                  ? {
                      display: "grid",
                      gridTemplateColumns: `repeat(${listCols}, minmax(0, 1fr))`,
                      gridAutoRows: `${t.px(OPTION_ROW_HEIGHT)}px`,
                      gap: 6,
                      alignContent: "start",
                      minHeight: 0,
                      flex: "1 1 auto",
                      overflow: "visible",
                    }
                  : {
                      display: "grid",
                      gridTemplateColumns: `repeat(${cardCols}, minmax(0, 1fr))`,
                      gridAutoRows: `minmax(${t.px(OPTION_CARD_HEIGHT)}px, max-content)`,
                      alignContent: "start",
                      gap: 10,
                      minHeight: 0,
                      flex: "1 1 auto",
                      overflow: "visible",
                    }
              }
            >
              {pageItems.map((tr: WebTariffPublic) => {
                const isCurrent = currentTariffId === tr.id;
                const { pricePerDay, devicesText, trafficText, isCfg } = tariffDetails(tr);
                const isHovered = switchHoverId === tr.id;
                const actionLabel = isCurrent
                  ? switchTariffCurrentBadge
                  : currentTariffId == null
                    ? switchTariffSelectLabel
                    : switchTariffUpgradeLabel;
                if (switchCompact) {
                  return (
                    <DefaultOptionRow
                      key={tr.id}
                      t={t}
                      title={tr.name}
                      leading={subIcon(22)}
                      meta={`${devicesText} · ${trafficText}${tr.duration_days > 0 ? ` · ${formatPeriod(tr.duration_days)}` : ""}`}
                      price={`${isCfg ? "от " : ""}${tr.price_rub.toLocaleString("ru-RU")} ₽`}
                      priceNote={listCols === 1 ? `~${formatPricePerDayValue(pricePerDay)} ₽ ${switchTariffPerDayLabel}` : undefined}
                      actionLabel={actionLabel}
                      badge={isCurrent ? switchTariffCurrentBadge : undefined}
                      selected={isCurrent}
                      disabled={isCurrent}
                      onClick={() => onPickTariff(tr.id)}
                    />
                  );
                }
                return (
                  <DefaultOptionCard
                    key={tr.id}
                    t={t}
                    selected={isCurrent}
                    hovered={isHovered && !isCurrent}
                    disabled={isCurrent}
                    onClick={() => onPickTariff(tr.id)}
                    onHoverChange={(value) => setSwitchHoverId(value ? tr.id : null)}
                    ariaLabel={`${tr.name} — ${actionLabel}`}
                  >
                    <span style={{ display: "flex", alignItems: "center", gap: 8, minWidth: 0 }}>
                      {subIcon(24)}
                      <span style={{ fontSize: t.font.lg, fontWeight: t.weight.bold, color: isCurrent ? t.accent : t.ink, minWidth: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                        {tr.name}
                      </span>
                    </span>
                    <span style={{ fontSize: t.font.sm, color: t.inkDim }}>
                      {devicesText} · {trafficText}{tr.duration_days > 0 ? ` · ${formatPeriod(tr.duration_days)}` : ""}
                    </span>
                    <span style={{ display: "flex", alignItems: "baseline", gap: 6 }}>
                      <span style={{ fontSize: t.font.xl, fontWeight: t.weight.bold, color: t.ink, fontVariantNumeric: "tabular-nums", lineHeight: 1 }}>
                        {isCfg ? "от " : ""}{tr.price_rub.toLocaleString("ru-RU")} ₽
                      </span>
                      <span style={{ fontSize: t.font.xs, color: t.inkMute }}>
                        ~{formatPricePerDayValue(pricePerDay)} ₽ {switchTariffPerDayLabel}
                      </span>
                    </span>
                  </DefaultOptionCard>
                );
              })}
              <DefaultOptionSlots count={perPage - pageItems.length} />
            </div>
            <DefaultPageDots
              t={t}
              page={page}
              totalPages={totalPages}
              onPick={setPage}
              label={switchTariffPageLabel}
            />
          </div>
        )}
      </div>
    );
}

import { useState } from "react";
import { Link } from "react-router-dom";
import { locale, t } from "../i18n";
import { get, type EditionSummary } from "../api";
import { Empty, Loading, SectionTitle, Stamp, useLoad } from "../components/ui";
import { PressImage } from "../components/ui";

const PAGE = 24;  // cards shown at once: each image is fetched only when it scrolls into view
const THUMB_W = 240;

/** Archive cards use a small cached thumbnail, versioned by the cover file's revision. */
function coverSrc(e: EditionSummary, width: number): string {
  const url = e.cover_url!;
  const sep = url.includes("?") ? "&" : "?";
  return `${url}${sep}w=${width}${e.cover_rev ? `&v=${e.cover_rev}` : ""}`;
}

export default function Editions() {
  const { data } = useLoad(() => get<EditionSummary[]>("/api/editions"), [], 20000);
  const [shown, setShown] = useState(PAGE);
  if (!data) return <Loading />;
  const visible = data.slice(0, shown);
  const remaining = data.length - visible.length;
  return (
    <div>
      <SectionTitle kicker={t("Arquivo")} title={t("Histórico de edições")} />
      {data.length === 0 && <Empty>{t("Nenhuma edição ainda. Use “Gerar jornal agora” na capa.")}</Empty>}
      <div className="editions-grid">
        {visible.map((e) => (
          <Link key={e.id} to={`/edicoes/${e.id}`}>
            {e.cover_url ? <div className="cover-frame"><PressImage src={coverSrc(e, THUMB_W)} width={THUMB_W} height={THUMB_W * 4 / 3} alt={t("Capa nº {n}", { n: e.number })} loading="lazy" decoding="async" /></div>
              : <div className="empty" style={{ aspectRatio: "3 / 4" }}>{e.status === "FAILED" ? t("falhou") : t("sem capa")}</div>}
            <div className="cap">Nº {e.number} · {new Date(e.date + "T12:00").toLocaleDateString(locale())}</div>
            <div className="small" style={{ fontFamily: "var(--display)", fontWeight: 700, lineHeight: 1.2 }}>{e.headline}</div>
            <div style={{ marginTop: 4 }}><Stamp status={e.status} /></div>
          </Link>
        ))}
      </div>
      {remaining > 0 && (
        <div className="center" style={{ marginTop: 24 }}>
          <button className="btn" onClick={() => setShown((n) => n + PAGE)}>
            {t("Mostrar mais ({n})", { n: Math.min(PAGE, remaining) })}
          </button>
        </div>
      )}
    </div>
  );
}

import { useEffect, useMemo, useState } from 'react'
import type {
  EngineerImpact,
  ImpactData,
  PullRequestEvidence,
  ReviewEvidence,
  ScoreComponent,
} from './types'

const SCORE_COLORS: Record<ScoreComponent, string> = {
  shipped: '#1E40AF',
  leverage: '#EA580C',
  reach: '#7DD3FC',
}

const COMPONENTS: ScoreComponent[] = ['shipped', 'leverage', 'reach']

function formatNumber(value: number) {
  return new Intl.NumberFormat('en-US').format(value)
}

function formatRank(value: number) {
  return Number.isInteger(value) ? value.toFixed(0) : value.toFixed(1)
}

function cleanText(value: string) {
  return value.replaceAll('—', ':').replaceAll('–', '-')
}

function formatDateRange(startValue: string, endValue: string) {
  const start = new Date(startValue)
  const end = new Date(endValue)
  const monthDay = new Intl.DateTimeFormat('en-US', {
    month: 'short',
    day: 'numeric',
    timeZone: 'UTC',
  })
  const endDate = new Intl.DateTimeFormat('en-US', {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
    timeZone: 'UTC',
  })
  return `${monthDay.format(start)} to ${endDate.format(end)}`
}

function shortPrTitle(title: string) {
  const withoutPrefix = cleanText(title)
    .replace(/^(?:feat|fix|chore|refactor|docs|test|perf|build|ci)(?:\([^)]*\))?:\s*/i, '')
    .trim()
  const label = withoutPrefix || cleanText(title)
  return label.length > 40 ? `${label.slice(0, 39).trimEnd()}…` : label
}

function shortArea(area: string) {
  const segment = area.split('/').filter(Boolean).at(-1) ?? area
  return segment.replaceAll('_', ' ')
}

function leaderboardHeadline(engineer: EngineerImpact) {
  const featuredPr =
    engineer.evidence.prs.find((pr) => !pr.reverted) ??
    engineer.evidence.prs[0]
  const title = featuredPr ? shortPrTitle(featuredPr.title) : 'Review impact'
  const area = engineer.primaryAreas[0]
    ? shortArea(engineer.primaryAreas[0])
    : 'cross-team'
  return `${title} · ${area}`
}

function ArrowIcon() {
  return (
    <svg aria-hidden="true" fill="none" viewBox="0 0 16 16">
      <path
        d="M5 11 11 5m0 0H6m5 0v5"
        stroke="currentColor"
        strokeLinecap="round"
        strokeLinejoin="round"
        strokeWidth="1.5"
      />
    </svg>
  )
}

function ScoreBreakdownBar({ engineer }: { engineer: EngineerImpact }) {
  const parts: { component: ScoreComponent | 'remainder'; value: number }[] =
    COMPONENTS.map((component) => ({
    component,
    value: engineer.score[component],
    })).filter((part) => part.value > 0)
  const remainder = Math.max(0, 100 - engineer.score.total)
  if (remainder > 0) {
    parts.push({ component: 'remainder', value: remainder })
  }

  return (
    <div
      aria-label={`Score breakdown: shipped ${engineer.score.shipped.toFixed(1)} out of 50, review leverage ${engineer.score.leverage.toFixed(1)} out of 30, reach ${engineer.score.reach.toFixed(1)} out of 20`}
      className="breakdown-bar"
      role="img"
      style={{
        gridTemplateColumns: parts.map((part) => `${part.value}fr`).join(' '),
      }}
    >
      {parts.map((part) => (
        <span
          className={part.component === 'remainder' ? 'is-remainder' : ''}
          key={part.component}
          style={{
            backgroundColor:
              part.component === 'remainder'
                ? undefined
                : SCORE_COLORS[part.component],
          }}
        />
      ))}
    </div>
  )
}

function ComponentBreakdown({
  data,
  engineer,
}: {
  data: ImpactData
  engineer: EngineerImpact
}) {
  return (
    <div className="component-grid">
      {COMPONENTS.map((component) => {
        const definition = data.methodology.components[component]
        const math = engineer.score.componentMath[component]
        const calculation = `${math.max} × ln(1 + ${math.raw}) ÷ ln(1 + ${math.cohortMaxRaw}) = ${engineer.score[component].toFixed(1)}`
        const formula = `${definition.formula} This engineer: ${calculation}.`
        return (
          <div
            aria-label={`${definition.label}. ${formula}`}
            className="component-stat"
            key={component}
            tabIndex={0}
            title={formula}
          >
            <span className="component-label">
              <i style={{ backgroundColor: SCORE_COLORS[component] }} />
              {definition.label}
            </span>
            <strong>
              {engineer.score[component].toFixed(1)}
              <span> / {definition.max}</span>
            </strong>
            <small>
              {engineer.score.componentPercentiles[component]}th percentile
            </small>
          </div>
        )
      })}
    </div>
  )
}

function LeaderboardRow({
  engineer,
  selected,
  onSelect,
}: {
  engineer: EngineerImpact
  selected: boolean
  onSelect: () => void
}) {
  return (
    <tr
      aria-selected={selected}
      className={selected ? 'is-selected' : ''}
      onClick={onSelect}
    >
      <td className="rank-cell">{engineer.rank}</td>
      <td className="engineer-cell">
        <button
          aria-current={selected ? 'true' : undefined}
          className="engineer-select"
          onClick={onSelect}
          type="button"
        >
          <img alt="" src={engineer.engineer.avatarUrl} />
          <span>
            <strong>{cleanText(engineer.engineer.name)}</strong>
            <small>{leaderboardHeadline(engineer)}</small>
          </span>
        </button>
      </td>
      <td className="number-cell">{formatNumber(engineer.substantiveReviewCount)}</td>
      <td
        className={`number-cell top-five-rate ${
          engineer.score.topFivePercent < 100 ? 'is-uncertain' : ''
        }`}
      >
        {engineer.score.topFivePercent}%
      </td>
      <td className="score-cell">{engineer.score.total.toFixed(1)}</td>
    </tr>
  )
}

function Leaderboard({
  data,
  selectedEngineer,
  onSelect,
}: {
  data: ImpactData
  selectedEngineer: EngineerImpact
  onSelect: (login: string) => void
}) {
  const lowerRanks = data.engineers.slice(5, 8)

  return (
    <section aria-labelledby="leaderboard-title" className="ranking-panel panel">
      <div className="panel-heading">
        <div>
          <h2 id="leaderboard-title">Top five</h2>
          <p>Select an engineer to inspect the evidence</p>
        </div>
      </div>

      <div className="table-scroll">
        <table className="leaderboard-table">
          <thead>
            <tr>
              <th scope="col">#</th>
              <th scope="col">Engineer</th>
              <th scope="col">Reviews</th>
              <th scope="col">Top-5 rate</th>
              <th scope="col">Score</th>
            </tr>
          </thead>
          <tbody>
            {data.engineers.slice(0, 5).map((engineer) => (
              <LeaderboardRow
                engineer={engineer}
                key={engineer.engineer.login}
                onSelect={() => onSelect(engineer.engineer.login)}
                selected={
                  selectedEngineer.engineer.login === engineer.engineer.login
                }
              />
            ))}
          </tbody>
        </table>
      </div>

      <div className="outside-ranking">
        <h3>Just outside the top five</h3>
        <div className="table-scroll">
          <table className="outside-table">
            <thead>
              <tr>
                <th scope="col">#</th>
                <th scope="col">Engineer</th>
                <th scope="col">Top-5 rate</th>
              </tr>
            </thead>
            <tbody>
              {lowerRanks.map((engineer) => (
                <tr
                  className={
                    selectedEngineer.engineer.login === engineer.engineer.login
                      ? 'is-selected'
                      : ''
                  }
                  key={engineer.engineer.login}
                  onClick={() => onSelect(engineer.engineer.login)}
                >
                  <td>{engineer.rank}</td>
                  <td>
                    <button
                      onClick={() => onSelect(engineer.engineer.login)}
                      type="button"
                    >
                      {cleanText(engineer.engineer.name)}
                    </button>
                  </td>
                  <td>{engineer.score.topFivePercent}%</td>
                </tr>
              ))}
              {data.pendingRanks.map((rank) => (
                <tr key={rank.rank}>
                  <td>{rank.rank}</td>
                  <td>{cleanText(rank.label)}</td>
                  <td>{cleanText(rank.robustnessLabel)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </section>
  )
}

function PullRequestRow({ pr }: { pr: PullRequestEvidence }) {
  const isFamily = pr.evidenceKind === 'template_family'

  return (
    <tr>
      <td className="pr-number">
        <a href={pr.url} rel="noreferrer" target="_blank">
          {isFamily ? `#${pr.number} rep.` : `#${pr.number}`}
        </a>
      </td>
      <td className="change-cell">
        {isFamily && pr.familySize ? (
          <>
            <strong>
              {cleanText(pr.title)}
              {pr.title.toLowerCase().includes('template')
                ? `, ${formatNumber(pr.familySize)} PRs`
                : `: ${formatNumber(pr.familySize)}-PR template family`}
              , counted as {pr.rawPoints.toFixed(2)} raw
            </strong>
            <span>
              Representative #{pr.number}:{' '}
              {cleanText(pr.representativeTitle ?? '')}
              {typeof pr.representativeRawPoints === 'number'
                ? ` · best member ${pr.representativeRawPoints.toFixed(2)} raw`
                : ''}
            </span>
          </>
        ) : (
          <>
            <strong>{cleanText(pr.title)}</strong>
            <span>{cleanText(pr.reason)}</span>
          </>
        )}
      </td>
      <td className="size-cell">
        {isFamily ? 'Family' : cleanText(pr.significance)}
        {pr.reverted && <small> · reverted</small>}
      </td>
      <td className={`points-cell ${pr.reverted ? 'is-reverted' : ''}`}>
        <strong>{pr.rawPoints.toFixed(2)} raw</strong>
        <a
          aria-label={`Open pull request ${pr.number} on GitHub`}
          href={pr.url}
          rel="noreferrer"
          target="_blank"
        >
          <ArrowIcon />
        </a>
      </td>
    </tr>
  )
}

function reviewStateLabel(state: ReviewEvidence['state']) {
  return cleanText(state.replaceAll('_', ' ').toLowerCase())
}

function ReviewRow({ review }: { review: ReviewEvidence }) {
  return (
    <tr>
      <td>
        <span className={`status-pill status-${review.state.toLowerCase()}`}>
          {reviewStateLabel(review.state)}
        </span>
      </td>
      <td className="review-change">
        <a href={review.url} rel="noreferrer" target="_blank">
          {cleanText(review.pullRequestTitle)}
        </a>
        <span>
          #{review.pullRequestNumber} · {formatNumber(review.commentCount)} comments
          {review.bodyPresent ? ' · review body' : ''}
        </span>
      </td>
      <td className="points-cell">
        <strong>{review.rawPoints.toFixed(2)} raw</strong>
        <a
          aria-label={`Open pull request ${review.pullRequestNumber} on GitHub`}
          href={review.url}
          rel="noreferrer"
          target="_blank"
        >
          <ArrowIcon />
        </a>
      </td>
    </tr>
  )
}

function DetailPanel({
  data,
  engineer,
}: {
  data: ImpactData
  engineer: EngineerImpact
}) {
  const reviews = engineer.evidence.reviews
    .filter(
      (review) =>
        review.substantive ??
        (review.commentCount > 0 ||
          review.bodyPresent ||
          review.state === 'CHANGES_REQUESTED'),
    )
    .slice(0, 3)

  return (
    <article aria-labelledby="profile-name" className="detail-panel panel">
      <header className="profile-header">
        <div className="profile-identity">
          <img alt="" src={engineer.engineer.avatarUrl} />
          <div>
            <h2 id="profile-name">{cleanText(engineer.engineer.name)}</h2>
            <div className="profile-meta">
              <span>@{engineer.engineer.login}</span>
              {engineer.primaryAreas.map((area) => (
                <span className="area-pill" key={area} title={cleanText(area)}>
                  {shortArea(cleanText(area))}
                </span>
              ))}
            </div>
          </div>
        </div>
        <div className="profile-score">
          <strong>
            {engineer.score.total.toFixed(1)}
            <span>/100</span>
          </strong>
          <small>
            Rank {engineer.rank} · top 5 in {engineer.score.topFivePercent}% of
            simulations
          </small>
        </div>
      </header>

      <p className="profile-summary">{cleanText(engineer.summary)}</p>

      <section aria-labelledby="breakdown-title" className="score-breakdown">
        <h3 id="breakdown-title">Score breakdown</h3>
        <ScoreBreakdownBar engineer={engineer} />
        <ComponentBreakdown data={data} engineer={engineer} />
      </section>

      <section aria-labelledby="shipped-title" className="evidence-section">
        <div className="section-heading">
          <h3 id="shipped-title">Shipped evidence</h3>
        </div>
        <div
          aria-label="Shipped evidence list"
          className="table-scroll evidence-scroll shipped-scroll"
          role="region"
          tabIndex={0}
        >
          <table className="evidence-table shipped-table">
            <thead>
              <tr>
                <th scope="col">PR</th>
                <th scope="col">Change</th>
                <th scope="col">Size</th>
                <th scope="col">Raw</th>
              </tr>
            </thead>
            <tbody>
              {engineer.evidence.prs.map((pr) => (
                <PullRequestRow
                  key={`${pr.evidenceKind ?? 'pull_request'}-${pr.number}`}
                  pr={pr}
                />
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section aria-labelledby="reviews-title" className="evidence-section">
        <div className="section-heading">
          <h3 id="reviews-title">Substantive reviews</h3>
          <span>
            {formatNumber(engineer.substantiveReviewCount)} total · top 3 by
            points
          </span>
        </div>
        {reviews.length > 0 ? (
          <div
            aria-label="Substantive reviews list"
            className="table-scroll evidence-scroll reviews-scroll"
            role="region"
            tabIndex={0}
          >
            <table className="evidence-table reviews-table">
              <thead>
                <tr>
                  <th scope="col">Verdict</th>
                  <th scope="col">PR</th>
                    <th scope="col">Raw</th>
                </tr>
              </thead>
              <tbody>
                {reviews.map((review) => (
                  <ReviewRow
                    key={`${review.pullRequestNumber}-${review.state}`}
                    review={review}
                  />
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="empty-table">No substantive reviews in this window.</p>
        )}
      </section>
    </article>
  )
}

function Header({ data }: { data: ImpactData }) {
  return (
    <header className="dashboard-header">
      <div className="title-row">
        <div>
          <p className="date-range">
            {formatDateRange(data.window.start, data.window.end)}
          </p>
          <h1>{cleanText(data.copy.title)}</h1>
          <p className="subtitle">Ranked by consequence, not activity.</p>
        </div>
        <a className="method-link" href="#method">
          How this is scored
        </a>
      </div>
      <div className="header-meta">
        <span>
          <strong>{formatNumber(data.completeness.fetchedPrCount)}</strong> merged
          PRs, {data.completeness.countsMatch ? 'matches GitHub' : 'GitHub count differs'}
        </span>
        <i>·</i>
        <span>
          <strong>{formatNumber(data.context.excludedBotPrCount)}</strong> bot PRs
          excluded
        </span>
        <i>·</i>
        <span>
          <strong>{formatNumber(data.context.humanAuthoredPrCount)}</strong> human
          PRs, all classified
        </span>
        <i>·</i>
        <span>
          <strong>{Math.round(data.context.aiAttributionPercent)}%</strong>{' '}
          AI-attributed, context only
        </span>
        <i>·</i>
        <span>Every point links to GitHub evidence</span>
      </div>
      <p className="agent-scale-callout">
        <strong>Agent-scale output:</strong> one engineer opened{' '}
        {formatNumber(data.context.agentScale.prCount)} PRs in 90 days, ~
        {formatNumber(
          Math.round(
            data.context.agentScale.templatedWarehousePrCount / 50,
          ) * 50,
        )}{' '}
        of them templated warehouse source integrations. Templated families are
        counted with diminishing returns, since per-PR scoring overcounts
        repeated work.
      </p>
    </header>
  )
}

type TabId = 'commits' | 'calculation' | 'robustness' | 'limitations'

function ActivityComparison({ data }: { data: ImpactData }) {
  const biggestMismatchLogin = useMemo(() => {
    let result = ''
    let largestMismatch = -1
    for (const row of data.activityComparison.combinedRows) {
      const mismatch = Math.max(
        Math.abs(row.impactRank - row.prRank),
        Math.abs(row.impactRank - row.linesChangedRank),
      )
      if (mismatch > largestMismatch) {
        largestMismatch = mismatch
        result = row.login
      }
    }
    return result
  }, [data.activityComparison.combinedRows])

  return (
    <div className="activity-comparison">
      <div className="activity-takeaway">
        <h3>Activity and impact disagree</h3>
        <p>{cleanText(data.activityComparison.spearman.interpretation)}</p>
      </div>
      <div className="table-scroll">
        <table className="activity-table">
          <thead>
            <tr>
              <th scope="col">Engineer</th>
              <th scope="col">Impact</th>
              <th scope="col">PRs</th>
              <th scope="col">Lines changed</th>
            </tr>
          </thead>
          <tbody>
            {data.activityComparison.combinedRows.map((row) => {
              const isBiggestMismatch = row.login === biggestMismatchLogin
              return (
                <tr
                  className={isBiggestMismatch ? 'biggest-mismatch' : ''}
                  key={row.login}
                >
                  <td>{cleanText(row.name)}</td>
                  <td>
                    <span className="method-rank">#{row.impactRank}</span>
                  </td>
                  <td>
                    {formatNumber(row.prCount)}{' '}
                    <span className="method-rank">
                      #{formatRank(row.prRank)}
                    </span>
                  </td>
                  <td>
                    {formatNumber(row.linesChanged)}{' '}
                    <span className="method-rank">
                      #{formatRank(row.linesChangedRank)}
                    </span>
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
    </div>
  )
}

function BottomTabs({ data }: { data: ImpactData }) {
  const [activeTab, setActiveTab] = useState<TabId>('commits')
  const tabs: { id: TabId; label: string }[] = [
    { id: 'commits', label: 'Why not count commits?' },
    { id: 'calculation', label: "How it's calculated" },
    { id: 'robustness', label: 'Robustness' },
    { id: 'limitations', label: "What this can't see" },
  ]

  return (
    <section className="method-panel panel" id="method">
      <div aria-label="Methodology" className="tab-list" role="tablist">
        {tabs.map((tab) => (
          <button
            aria-controls="method-tabpanel"
            aria-selected={activeTab === tab.id}
            className={activeTab === tab.id ? 'is-active' : ''}
            id={`method-tab-${tab.id}`}
            key={tab.id}
            onClick={() => setActiveTab(tab.id)}
            role="tab"
            type="button"
          >
            {tab.label}
          </button>
        ))}
      </div>

      <div
        aria-labelledby={`method-tab-${activeTab}`}
        className="tab-content"
        id="method-tabpanel"
        role="tabpanel"
      >
        {activeTab === 'commits' && <ActivityComparison data={data} />}

        {activeTab === 'calculation' && (
          <div className="calculation-layout">
            <p>{cleanText(data.methodology.formula)}</p>
            <div className="table-scroll">
              <table>
                <thead>
                  <tr>
                    <th scope="col">Component</th>
                    <th scope="col">Weight</th>
                    <th scope="col">Maximum</th>
                  </tr>
                </thead>
                <tbody>
                  {COMPONENTS.map((component) => (
                    <tr key={component}>
                      <td>{data.methodology.components[component].label}</td>
                      <td>
                        {Math.round(
                          data.methodology.scoreWeights[component] * 100,
                        )}
                        %
                      </td>
                      <td>{data.methodology.components[component].max} points</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}

        {activeTab === 'robustness' && (
          <p className="single-tab-copy">
            {cleanText(data.methodology.robustnessExplanation)}
          </p>
        )}

        {activeTab === 'limitations' && (
          <p className="single-tab-copy">
            {cleanText(data.methodology.limitations)}
          </p>
        )}
      </div>
    </section>
  )
}

function Dashboard({ data }: { data: ImpactData }) {
  const [selectedLogin, setSelectedLogin] = useState(
    data.engineers[0]?.engineer.login ?? '',
  )
  const selectedEngineer = useMemo(
    () =>
      data.engineers.find(
        (engineer) => engineer.engineer.login === selectedLogin,
      ) ?? data.engineers[0],
    [data.engineers, selectedLogin],
  )

  if (!selectedEngineer) {
    return <div className="empty-state">No ranked engineers in this dataset.</div>
  }

  return (
    <div className="dashboard-shell">
      <Header data={data} />
      <main className="dashboard-main">
        <Leaderboard
          data={data}
          onSelect={setSelectedLogin}
          selectedEngineer={selectedEngineer}
        />
        <DetailPanel data={data} engineer={selectedEngineer} />
      </main>
      <BottomTabs data={data} />
    </div>
  )
}

export default function App() {
  const [data, setData] = useState<ImpactData | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const controller = new AbortController()
    fetch('/data.json', { signal: controller.signal })
      .then((response) => {
        if (!response.ok) {
          throw new Error(`Could not load data (${response.status})`)
        }
        return response.json() as Promise<ImpactData>
      })
      .then(setData)
      .catch((fetchError: unknown) => {
        if (fetchError instanceof Error && fetchError.name !== 'AbortError') {
          setError(fetchError.message)
        }
      })
    return () => controller.abort()
  }, [])

  if (error) {
    return <div className="empty-state error-state">{error}</div>
  }

  if (!data) {
    return <div className="empty-state">Loading impact evidence...</div>
  }

  return <Dashboard data={data} />
}

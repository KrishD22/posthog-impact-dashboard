export type ScoreComponent = 'shipped' | 'leverage' | 'reach'

export interface ImpactData {
  schemaVersion: 4
  generatedAt: string
  dataStatus: {
    kind: 'mock' | 'computed'
    label: string
    detail: string
    classificationComplete: boolean
    classifiedPrCount?: number
    requiredPrCount?: number
  }
  copy: {
    title: string
    subtitle: string
  }
  window: {
    start: string
    end: string
    days: number
  }
  completeness: {
    fetchedPrCount: number
    githubPrCount: number
    countsMatch: boolean
  }
  context: {
    excludedBotPrCount: number
    humanAuthoredPrCount: number
    aiAttributedHumanPrCount: number
    aiAttributionPercent: number
    agentScale: {
      login: string
      prCount: number
      templatedWarehousePrCount: number
    }
  }
  methodology: {
    scoreWeights: Record<ScoreComponent, number>
    components: Record<ScoreComponent, ComponentDefinition>
    rubberStampFactor: number
    rubberStampFactorRange: [number, number]
    sensitivityRuns: number
    simulationSeed: number
    generatedFilesExcluded: boolean
    formula: string
    robustnessExplanation: string
    limitations: string
  }
  activityComparison: {
    prCountTop: ActivityComparisonRow[]
    linesChangedTop: ActivityComparisonRow[]
    combinedRows: CombinedActivityRow[]
    spearman: {
      coefficient: number
      sampleSize: number
      top30Coefficient: number
      top30SampleSize: number
      interpretation: string
    }
  }
  pendingRanks: PendingRank[]
  engineers: EngineerImpact[]
}

export interface ComponentDefinition {
  label: string
  max: number
  formula: string
}

export interface ActivityComparisonRow {
  login: string
  name: string
  impactRank: number
  activityRank: number
  prCount: number
  linesChanged: number
  outsideTop15: boolean
  reason: string
  metric: 'prCount' | 'linesChanged'
}

export interface CombinedActivityRow {
  login: string
  name: string
  impactRank: number
  prCount: number
  prRank: number
  linesChanged: number
  linesChangedRank: number
}

export interface PendingRank {
  rank: number
  label: string
  robustnessLabel: string
}

export interface EngineerImpact {
  rank: number
  engineer: {
    login: string
    name: string
    avatarUrl: string
  }
  score: {
    total: number
    shipped: number
    leverage: number
    reach: number
    topFivePercent: number
    componentPercentiles: Record<ScoreComponent, number>
    componentMath: Record<ScoreComponent, {
      raw: number
      cohortMaxRaw: number
      max: number
    }>
  }
  why: string
  summary: string
  substantiveReviewCount: number
  primaryAreas: string[]
  evidence: {
    prs: PullRequestEvidence[]
    reviews: ReviewEvidence[]
    reach: ReachEvidence[]
  }
}

export interface PullRequestEvidence {
  number: number
  title: string
  url: string
  evidenceKind?: 'pull_request' | 'template_family'
  area: string
  type: string
  significance: 'trivial' | 'small' | 'medium' | 'large'
  points: number
  rawPoints: number
  reason: string
  reverted: boolean
  revertedBy?: number[]
  familySize?: number
  templateFamily?: boolean
  familyPattern?: string
  representativeTitle?: string
  representativeRawPoints?: number
}

export interface ReviewEvidence {
  pullRequestNumber: number
  pullRequestTitle: string
  url: string
  state: 'APPROVED' | 'COMMENTED' | 'CHANGES_REQUESTED'
  commentCount: number
  bodyPresent: boolean
  substantive?: boolean
  rubberStamp?: boolean
  points: number
  rawPoints: number
}

export interface ReachEvidence {
  area: string
  prCount: number
  sharedCore: boolean
  dominant?: boolean
  points: number
}

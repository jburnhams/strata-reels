// A form for the settings of one filter kind, drawn from the server's description of them (`effects.schema`, through
// GET /api/filter-kinds), so an effect added in strata-python has its form here with no change. One control per setting by its
// kind: a slider where both ends are known (else a number field), a switch for a yes/no, a select for a choice. Settings are
// grouped by their `group`. A setting of a kind this form cannot draw (a list of waypoints) is named as belonging to the kind's own
// editor (`filterEditors.ts`), never hidden or drawn wrongly. Every change is reported at once; saving is the caller's (the panel
// debounces nothing: a slider reports on release, so one drag is one saved revision).

import { useEffect, useRef, useState } from 'react'
import { Field, Input, NativeSelect, NumberField, Slider, Switch } from 'strata-react'
import type { Setting } from './filterDoc'

/** The kinds this form draws. */
export const DRAWN = new Set(['float', 'int', 'bool', 'choice'])

const titled = (s: Setting): string => (s.unit ? `${s.label} (${s.unit})` : s.label)

export function ParamForm({
  settings,
  values,
  onChange,
  disabled,
}: {
  settings: readonly Setting[]
  values: Record<string, unknown>
  /** One setting's new value. */
  onChange: (name: string, value: unknown) => void
  disabled?: boolean
}) {
  const drawn = settings.filter(s => DRAWN.has(s.kind))
  const apart = settings.filter(s => !DRAWN.has(s.kind))
  const groups = [...new Set(drawn.map(s => s.group))]
  return (
    <div className="grid gap-4">
      {groups.map(g => (
        <fieldset key={g} className="grid gap-3" disabled={disabled}>
          {g && <legend className="type-label">{g}</legend>}
          {drawn
            .filter(s => s.group === g)
            .map(s => (
              <Control key={s.name} setting={s} value={values[s.name]} onChange={v => onChange(s.name, v)} disabled={disabled} />
            ))}
        </fieldset>
      ))}
      {apart.length > 0 && (
        <p className="type-body-sm text-muted-foreground">{apart.map(s => s.label).join(', ')}: set in this filter's own editor.</p>
      )}
    </div>
  )
}

function Control({
  setting: s,
  value,
  onChange,
  disabled,
}: {
  setting: Setting
  value: unknown
  onChange: (v: unknown) => void
  disabled?: boolean
}) {
  if (s.kind === 'bool')
    return <Switch label={s.label} detail={s.help || undefined} on={value === true} onChange={onChange} disabled={disabled} />
  // A word with no list to choose from (the pause's sign word): free text, saved when the field is left.
  if (s.kind === 'choice' && s.choices.length === 0)
    return <Word setting={s} value={String(value)} onChange={onChange} disabled={disabled} />
  if (s.kind === 'choice') {
    return (
      <Field label={s.label} hint={s.help || undefined}>
        <NativeSelect value={String(value)} onChange={e => onChange(e.target.value)} disabled={disabled}>
          {s.choices.map(c => (
            <option key={c} value={c}>
              {c}
            </option>
          ))}
        </NativeSelect>
      </Field>
    )
  }
  const step = s.step ?? undefined
  const num = Number(value)
  if (s.min !== null && s.max !== null) return <Released setting={s} num={num} step={step} onChange={onChange} disabled={disabled} />
  return (
    <Field label={titled(s)} hint={s.help || undefined}>
      <NumberField
        value={num}
        // A cleared field goes back to the setting's default.
        onChange={v => onChange(v ?? s.default)}
        min={s.min ?? undefined}
        max={s.max ?? undefined}
        step={step}
        disabled={disabled}
        aria-label={titled(s)}
      />
    </Field>
  )
}

function Word({
  setting: s,
  value,
  onChange,
  disabled,
}: {
  setting: Setting
  value: string
  onChange: (v: unknown) => void
  disabled?: boolean
}) {
  const [typed, setTyped] = useState(value)
  return (
    <Field label={s.label} hint={s.help}>
      <Input value={typed} onChange={e => setTyped(e.target.value)} onBlur={() => typed !== value && onChange(typed)} disabled={disabled} />
    </Field>
  )
}

/** How long a slider rests before its value is saved: a drag settles into one saved edit, not one per step. */
export const REST_MS = 500

/** A slider that holds its value while it moves and reports it once it has rested, so a drag is one saved edit, not a request per
 *  step. (strata-react's `Slider` reports every step and has no end-of-drag callback; `RangeSlider` has one but is for two values.)
 *  A value still waiting when the control goes away is reported then, never lost. */
function Released({
  setting: s,
  num,
  step,
  onChange,
  disabled,
}: {
  setting: Setting
  num: number
  step: number | undefined
  onChange: (v: unknown) => void
  disabled?: boolean
}) {
  const [held, setHeld] = useState<number | null>(null)
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const waiting = useRef<number | null>(null)
  const report = useRef(onChange)
  report.current = onChange
  const flush = () => {
    clearTimeout(timer.current)
    report.current(waiting.current as number) // only the timer calls this, after a value was held
    waiting.current = null
    setHeld(null)
  }
  useEffect(
    () => () => {
      clearTimeout(timer.current)
      if (waiting.current !== null) report.current(waiting.current)
    },
    [],
  )
  return (
    <Field label={titled(s)} hint={s.help || undefined}>
      <Slider
        value={held ?? num}
        onChange={v => {
          setHeld(v)
          waiting.current = v
          clearTimeout(timer.current)
          timer.current = setTimeout(flush, REST_MS)
        }}
        min={s.min as number}
        max={s.max as number}
        step={step}
        editable
        disabled={disabled}
        aria-label={titled(s)}
      />
    </Field>
  )
}

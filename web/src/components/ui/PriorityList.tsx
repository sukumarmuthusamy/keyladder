import {
  DndContext,
  KeyboardSensor,
  PointerSensor,
  closestCenter,
  useSensor,
  useSensors,
} from '@dnd-kit/core';
import type { Announcements, DragEndEvent, UniqueIdentifier } from '@dnd-kit/core';
import {
  SortableContext,
  arrayMove,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import { ChevronDown, ChevronUp, GripVertical } from 'lucide-react';
import { useEffect, useId, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { cx } from '@/lib/cx';
import { IconButton } from './IconButton';
import styles from './PriorityList.module.css';

export interface PriorityItem {
  id: string;
  /** Plain text name, used in announcements and button labels. */
  name: string;
  /** Rich label (defaults to name). */
  label?: ReactNode;
  description?: ReactNode;
  /** Right-aligned details (status pills, quota). */
  meta?: ReactNode;
}

export interface PriorityListProps {
  /** Accessible name of the ladder, e.g. "Credential priority for Gemini". */
  label: string;
  items: PriorityItem[];
  /** Emits the full ordered id list after every move. Lower index = tried first. */
  onReorder: (orderedIds: string[]) => void;
  disabled?: boolean;
  /** First displayed number (default 1). */
  start?: number;
}

type FocusTarget = { id: string; action: 'up' | 'down' | 'handle' } | null;

/**
 * The ladder. Three equivalent ways to reorder:
 *  1. drag the handle with a pointer;
 *  2. focus the handle, Space/Enter to pick up, ↑/↓ to move, Space/Enter to drop, Esc to cancel;
 *  3. "Move up" / "Move down" buttons.
 * Every move is announced through a polite live region with the new position.
 */
export function PriorityList({ label, items, onReorder, disabled, start = 1 }: PriorityListProps) {
  const instructionsId = useId();
  const [message, setMessage] = useState('');
  const [focusTarget, setFocusTarget] = useState<FocusTarget>(null);
  const buttons = useRef(new Map<string, HTMLButtonElement | null>());

  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 4 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );

  const nameOf = (id: UniqueIdentifier) => items.find((i) => i.id === id)?.name ?? String(id);
  const posOf = (id: UniqueIdentifier) => items.findIndex((i) => i.id === id) + start;
  const total = items.length;

  useEffect(() => {
    if (!focusTarget) return;
    buttons.current.get(`${focusTarget.id}:${focusTarget.action}`)?.focus();
  }, [focusTarget, items]);

  function move(from: number, to: number, via: 'button' | 'drag') {
    if (to < 0 || to >= items.length || from === to) return;
    const moved = items[from];
    if (!moved) return;
    const next = arrayMove(items, from, to);
    onReorder(next.map((i) => i.id));
    if (via === 'button') {
      setMessage(`${moved.name} moved to position ${to + start} of ${total}.`);
    }
  }

  function onButton(index: number, dir: -1 | 1) {
    const item = items[index];
    if (!item) return;
    const to = index + dir;
    move(index, to, 'button');
    // Keep focus on the moved item's control; switch direction when it reaches an end.
    const atTop = to === 0;
    const atBottom = to === items.length - 1;
    const action = dir === -1 ? (atTop ? 'down' : 'up') : atBottom ? 'up' : 'down';
    setFocusTarget({ id: item.id, action });
  }

  const announcements: Announcements = {
    onDragStart: ({ active }) =>
      `Picked up ${nameOf(active.id)} at position ${posOf(active.id)} of ${total}.`,
    onDragOver: ({ active, over }) =>
      over
        ? `${nameOf(active.id)} is over position ${posOf(over.id)} of ${total}.`
        : `${nameOf(active.id)} is no longer over the list.`,
    onDragEnd: ({ active, over }) =>
      over
        ? `${nameOf(active.id)} dropped at position ${posOf(over.id)} of ${total}.`
        : `${nameOf(active.id)} dropped.`,
    onDragCancel: ({ active }) =>
      `Reorder cancelled. ${nameOf(active.id)} returned to position ${posOf(active.id)}.`,
  };

  function onDragEnd({ active, over }: DragEndEvent) {
    if (!over || active.id === over.id) return;
    const from = items.findIndex((i) => i.id === active.id);
    const to = items.findIndex((i) => i.id === over.id);
    move(from, to, 'drag');
  }

  return (
    <div className={styles.wrap}>
      <p id={instructionsId} className="sr-only">
        To reorder with the keyboard, focus a drag handle and press Space to pick it up, use the up
        and down arrow keys to move, then Space to drop or Escape to cancel. Or use the Move up and
        Move down buttons.
      </p>
      <DndContext
        sensors={sensors}
        collisionDetection={closestCenter}
        onDragEnd={onDragEnd}
        accessibility={{ announcements, screenReaderInstructions: { draggable: '' } }}
      >
        <SortableContext
          items={items.map((i) => i.id)}
          strategy={verticalListSortingStrategy}
          disabled={disabled}
        >
          <ol className={styles.list} aria-label={label}>
            {items.map((item, index) => (
              <Row
                key={item.id}
                item={item}
                position={index + start}
                isFirst={index === 0}
                isLast={index === items.length - 1}
                disabled={disabled}
                describedBy={instructionsId}
                onUp={() => onButton(index, -1)}
                onDown={() => onButton(index, 1)}
                register={(action, el) => buttons.current.set(`${item.id}:${action}`, el)}
              />
            ))}
          </ol>
        </SortableContext>
      </DndContext>
      <div className="sr-only" role="status" aria-live="polite" aria-atomic="true">
        {message}
      </div>
    </div>
  );
}

interface RowProps {
  item: PriorityItem;
  position: number;
  isFirst: boolean;
  isLast: boolean;
  disabled: boolean | undefined;
  describedBy: string;
  onUp: () => void;
  onDown: () => void;
  register: (action: 'up' | 'down' | 'handle', el: HTMLButtonElement | null) => void;
}

function Row({
  item,
  position,
  isFirst,
  isLast,
  disabled,
  describedBy,
  onUp,
  onDown,
  register,
}: RowProps) {
  const {
    attributes,
    listeners,
    setNodeRef,
    setActivatorNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({
    id: item.id,
    disabled,
  });
  return (
    <li
      ref={setNodeRef}
      className={cx(styles.row, isDragging && styles.dragging)}
      style={{ transform: CSS.Translate.toString(transform), transition }}
    >
      <span className={styles.position} aria-hidden="true">
        {position}
      </span>
      <button
        type="button"
        ref={(el) => {
          setActivatorNodeRef(el);
          register('handle', el);
        }}
        className={styles.handle}
        {...attributes}
        {...listeners}
        aria-roledescription="sortable"
        aria-label={`Reorder ${item.name}, position ${position}`}
        aria-describedby={describedBy}
        disabled={disabled}
      >
        <GripVertical size={16} aria-hidden="true" />
      </button>
      <div className={styles.main}>
        <span className={styles.name}>
          <span className="sr-only">{position}. </span>
          {item.label ?? item.name}
        </span>
        {item.description ? <span className={styles.description}>{item.description}</span> : null}
      </div>
      {item.meta ? <div className={styles.meta}>{item.meta}</div> : null}
      <div className={styles.moves}>
        <IconButton
          ref={(el) => register('up', el)}
          size="sm"
          label={`Move ${item.name} up`}
          icon={<ChevronUp />}
          disabled={disabled || isFirst}
          onClick={onUp}
          tooltip={false}
        />
        <IconButton
          ref={(el) => register('down', el)}
          size="sm"
          label={`Move ${item.name} down`}
          icon={<ChevronDown />}
          disabled={disabled || isLast}
          onClick={onDown}
          tooltip={false}
        />
      </div>
    </li>
  );
}

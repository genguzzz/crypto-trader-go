package store

import (
	"path/filepath"
	"testing"
)

// smallBatches makes retention deletes span several batches (#21).
func smallBatches(t *testing.T, n int) {
	t.Helper()
	b, g := pruneBatch, pruneGap
	pruneBatch, pruneGap = n, 0
	t.Cleanup(func() { pruneBatch, pruneGap = b, g })
}

func openTestTape(t *testing.T) *Tape {
	t.Helper()
	tp, err := OpenTape(filepath.Join(t.TempDir(), "tape.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { tp.DB.Close() })
	return tp
}

func count(t *testing.T, tp *Tape, q string, args ...any) int {
	t.Helper()
	var n int
	if err := tp.DB.QueryRow(q, args...).Scan(&n); err != nil {
		t.Fatal(err)
	}
	return n
}

// seed stores minutes 1..n for every instrument in tape and book_1m, and one wall per minute
// (t1 = minute) for the first instrument.
func seed(t *testing.T, tp *Tape, n int64, insts ...string) {
	t.Helper()
	var rows []TapeRow
	var mins []BookMin
	var walls []Wall
	for _, id := range insts {
		for ts := int64(1); ts <= n; ts++ {
			rows = append(rows, TapeRow{InstID: id, Ts: ts, N: 1, Data: []byte{1, 2, 3}})
			mins = append(mins, BookMin{InstID: id, Ts: ts, Mid: 1})
		}
	}
	for ts := int64(1); ts <= n; ts++ {
		// The caller owns wall IDs (PutWalls is INSERT OR REPLACE), so each needs its own.
		walls = append(walls, Wall{ID: ts, InstID: insts[0], Px: 1, T0: ts, T1: ts, Outcome: "pulled"})
	}
	if err := tp.PutTape(rows); err != nil {
		t.Fatal(err)
	}
	if err := tp.PutBookMins(mins); err != nil {
		t.Fatal(err)
	}
	if err := tp.PutWalls(walls); err != nil {
		t.Fatal(err)
	}
}

func TestPruneDeletesInBatchesAndKeepsBoundary(t *testing.T) {
	smallBatches(t, 3)
	tp := openTestTape(t)
	seed(t, tp, 10, "A-USDT-SWAP", "B-USDT-SWAP")

	// tape ts<6: 5 minutes x 2 coins = 10 rows (batches 3+3+3+1);
	// walls t1<4: 3 rows (exactly one full batch, then an empty one);
	// book_1m ts<4: 3 x 2 = 6 rows (two full batches, WITHOUT ROWID table).
	n, err := tp.Prune(6, 4)
	if err != nil {
		t.Fatal(err)
	}
	if n != 19 {
		t.Fatalf("pruned %d rows, want 19", n)
	}
	if got := count(t, tp, `SELECT COUNT(*) FROM tape WHERE ts<6`); got != 0 {
		t.Errorf("tape rows before cutoff left: %d", got)
	}
	if got := count(t, tp, `SELECT COUNT(*) FROM tape`); got != 10 {
		t.Errorf("tape rows kept: %d, want 10 (ts 6..10 x 2)", got)
	}
	if got := count(t, tp, `SELECT COUNT(*) FROM tape WHERE ts=6`); got != 2 {
		t.Errorf("cutoff minute must be kept, got %d rows", got)
	}
	if got := count(t, tp, `SELECT COUNT(*) FROM walls`); got != 7 {
		t.Errorf("walls kept: %d, want 7 (t1 4..10)", got)
	}
	if got := count(t, tp, `SELECT MIN(t1) FROM walls`); got != 4 {
		t.Errorf("oldest wall kept: t1=%d, want 4", got)
	}
	if got := count(t, tp, `SELECT COUNT(*) FROM book_1m`); got != 14 {
		t.Errorf("book minutes kept: %d, want 14 (ts 4..10 x 2)", got)
	}
}

func TestPruneExceptKeepsListedCoins(t *testing.T) {
	smallBatches(t, 2)
	tp := openTestTape(t)
	seed(t, tp, 5, "A-USDT-SWAP", "B-USDT-SWAP", "C-USDT-SWAP")

	n, err := tp.PruneExcept([]string{"A-USDT-SWAP"}, 4)
	if err != nil {
		t.Fatal(err)
	}
	if n != 6 { // ts 1..3 of B and C
		t.Fatalf("pruned %d rows, want 6", n)
	}
	if got := count(t, tp, `SELECT COUNT(*) FROM tape WHERE inst_id='A-USDT-SWAP'`); got != 5 {
		t.Errorf("kept coin lost rows: %d of 5 left", got)
	}
	if got := count(t, tp, `SELECT COUNT(*) FROM tape WHERE inst_id<>'A-USDT-SWAP' AND ts<4`); got != 0 {
		t.Errorf("rows of other coins before cutoff left: %d", got)
	}

	// No keep list: every coin is cut. Left now: A ts 1..5, B and C ts 4..5, so ts<5 is
	// A 1..4 (4 rows) + B 4 + C 4 = 6.
	if n, err = tp.PruneExcept(nil, 5); err != nil {
		t.Fatal(err)
	}
	if n != 6 {
		t.Fatalf("pruned %d rows without a keep list, want 6", n)
	}
	if got := count(t, tp, `SELECT COUNT(*) FROM tape WHERE ts<5`); got != 0 {
		t.Errorf("rows before cutoff left: %d", got)
	}
}

func TestPruneEmpty(t *testing.T) {
	smallBatches(t, 3)
	tp := openTestTape(t)
	if n, err := tp.Prune(100, 100); err != nil || n != 0 {
		t.Fatalf("Prune on empty tape = %d, %v", n, err)
	}
	if n, err := tp.PruneExcept([]string{"A-USDT-SWAP"}, 100); err != nil || n != 0 {
		t.Fatalf("PruneExcept on empty tape = %d, %v", n, err)
	}
}

#!/usr/bin/env python3
# =============================================================
# train_maintenance.py — Entraînement du modèle de maintenance prédictive
#
# Dataset : AI4I 2020 Predictive Maintenance Dataset
# Source  : https://www.kaggle.com/datasets/stephanmatzka/predictive-maintenance-dataset-ai4i-2020
# Fichier attendu : ai4i2020.csv (dans le même dossier)
#
# Produit :
#   maintenance_model.pkl   — modèles Random Forest (classifier + régresseur)
#   maintenance_scaler.pkl  — StandardScaler pour les features
#   maintenance_report.txt  — rapport de performance complet
#
# Mapping AI4I → NetTwin :
#   Air temperature [K]     → temperature  (DHT11 ESP8266)
#   Process temperature [K] → cpu_temp     (RPi)
#   Rotational speed [rpm]  → rfid_rate×60 (lectures RFID/min)
#   Torque [Nm]             → cpu_load×100 (charge CPU normalisée)
#   Tool wear [min]         → uptime_min   (uptime board)
# =============================================================

import os
import sys
import json
import warnings
import numpy as np
import pandas as pd
import joblib
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from sklearn.ensemble         import RandomForestClassifier, RandomForestRegressor
from sklearn.model_selection  import train_test_split, cross_val_score, StratifiedKFold
from sklearn.preprocessing    import StandardScaler
from sklearn.metrics          import (
    classification_report, confusion_matrix,
    roc_auc_score, mean_absolute_error, r2_score,
)
from sklearn.utils            import resample

warnings.filterwarnings("ignore")

# ── Configuration ──────────────────────────────────────────────
DATASET_PATH  = "ai4i2020.csv"
MODEL_OUT     = "maintenance_model.pkl"
SCALER_OUT    = "maintenance_scaler.pkl"
REPORT_OUT    = "maintenance_report.txt"

RANDOM_STATE  = 42
TEST_SIZE     = 0.20
CV_FOLDS      = 5

# Hyperparamètres Random Forest (équilibrés pour ESP/RPi — pas besoin de GPU)
RF_PARAMS_CLF = {
    "n_estimators": 200,
    "max_depth":    12,
    "min_samples_split": 5,
    "min_samples_leaf":  2,
    "class_weight": "balanced",   # gère le déséquilibre classes (peu de pannes)
    "random_state": RANDOM_STATE,
    "n_jobs":      -1,
}

RF_PARAMS_REG = {
    "n_estimators": 150,
    "max_depth":    10,
    "min_samples_split": 5,
    "random_state": RANDOM_STATE,
    "n_jobs":      -1,
}


# ══════════════════════════════════════════════════════════════
# 1. Chargement et validation du dataset
# ══════════════════════════════════════════════════════════════

def load_dataset(path: str) -> pd.DataFrame:
    print(f"[1/7] Chargement du dataset : {path}")

    if not os.path.exists(path):
        print(f"\n  ERREUR : '{path}' non trouvé.")
        print("  Téléchargez AI4I 2020 depuis :")
        print("  https://www.kaggle.com/datasets/stephanmatzka/predictive-maintenance-dataset-ai4i-2020")
        print("\n  Ou générez un dataset synthétique avec --synthetic\n")
        sys.exit(1)

    df = pd.read_csv(path)
    print(f"  → {len(df)} lignes, {len(df.columns)} colonnes chargées.")

    # Normaliser les noms de colonnes (AI4I a des espaces et crochets)
    df.columns = (
        df.columns
        .str.strip()
        .str.lower()
        .str.replace(r"[\s\[\]]", "_", regex=True)
        .str.replace(r"_+", "_", regex=True)
        .str.strip("_")
    )

    print(f"  Colonnes : {list(df.columns)}")
    return df


# ══════════════════════════════════════════════════════════════
# 2. Nettoyage et feature engineering
# ══════════════════════════════════════════════════════════════

def prepare_features(df: pd.DataFrame) -> tuple:
    print("\n[2/7] Préparation des features...")

    # ── Colonnes AI4I attendues ───────────────────────────────
    # Noms possibles selon la version du CSV
    col_map = {
        "air_temperature_k":    ["air_temperature_k", "air_temperature"],
        "process_temperature_k":["process_temperature_k", "process_temperature"],
        "rotational_speed_rpm": ["rotational_speed_rpm", "rotational_speed"],
        "torque_nm":            ["torque_nm", "torque"],
        "tool_wear_min":        ["tool_wear_min", "tool_wear"],
        "machine_failure":      ["machine_failure"],
        "twf":                  ["twf"],
        "hdf":                  ["hdf"],
        "pwf":                  ["pwf"],
        "osf":                  ["osf"],
        "rnf":                  ["rnf"],
    }

    # Résolution des noms de colonnes réels
    resolved = {}
    for canonical, candidates in col_map.items():
        found = None
        for c in candidates:
            if c in df.columns:
                found = c
                break
        if found:
            resolved[canonical] = found
        else:
            print(f"  AVERTISSEMENT : colonne '{canonical}' non trouvée.")

    # ── Features (X) ─────────────────────────────────────────
    feature_cols = [
        resolved.get("air_temperature_k"),
        resolved.get("process_temperature_k"),
        resolved.get("rotational_speed_rpm"),
        resolved.get("torque_nm"),
        resolved.get("tool_wear_min"),
    ]
    feature_cols = [c for c in feature_cols if c is not None]

    if len(feature_cols) < 5:
        print(f"  ERREUR : seulement {len(feature_cols)}/5 features trouvées.")
        print("  Vérifiez que vous utilisez bien le dataset AI4I 2020.")
        sys.exit(1)

    X = df[feature_cols].copy()

    # ── Feature engineering (enrichissement) ─────────────────
    # Delta température (process - air) → proxy dissipation thermique
    X["delta_temp"]    = df[resolved["process_temperature_k"]] - df[resolved["air_temperature_k"]]

    # Puissance (torque × vitesse angulaire) → proxy charge
    X["power_proxy"]   = df[resolved["torque_nm"]] * df[resolved["rotational_speed_rpm"]] / 9550.0

    # Ratio usure × charge → OSF proxy
    X["wear_torque"]   = df[resolved["tool_wear_min"]] * df[resolved["torque_nm"]]

    print(f"  Features finales ({len(X.columns)}) : {list(X.columns)}")

    # ── Cibles ───────────────────────────────────────────────
    y_binary = df[resolved["machine_failure"]].astype(int)   # 0/1

    # Type de panne (multi-classe : 0=none, 1=HDF, 2=TWF, 3=PWF, 4=OSF, 5=RNF)
    y_type = np.zeros(len(df), dtype=int)
    type_cols = {"hdf": 1, "twf": 2, "pwf": 3, "osf": 4, "rnf": 5}
    for col_key, label in type_cols.items():
        if col_key in resolved and resolved[col_key] in df.columns:
            mask = df[resolved[col_key]].astype(int) == 1
            y_type[mask] = label

    # Score de dégradation (0→1) — synthétisé depuis les features
    temp_norm = (X[resolved["air_temperature_k"]] - 295) / 20
    wear_norm = X[resolved["tool_wear_min"]] / 250
    load_norm = X[resolved["torque_nm"]] / 80
    y_degradation = np.clip((temp_norm * 0.3 + wear_norm * 0.4 + load_norm * 0.3), 0, 1)
    y_degradation = y_degradation.values

    # Temps avant panne (minutes) — estimation heuristique
    # Basé sur l'usure restante jusqu'à la panne observée
    y_ttf = np.where(
        y_binary == 1,
        0.0,
        np.clip(250 - X[resolved["tool_wear_min"]].values, 0, 300)
    ).astype(float)

    print(f"  Distribution pannes : {y_binary.sum()} pannes / {len(y_binary)} total "
          f"({y_binary.mean()*100:.1f}%)")

    return X, y_binary, y_type, y_degradation, y_ttf, list(X.columns)


# ══════════════════════════════════════════════════════════════
# 3. Génération de dataset synthétique (fallback sans AI4I)
# ══════════════════════════════════════════════════════════════

def generate_synthetic_dataset(n_samples: int = 10000) -> pd.DataFrame:
    """
    Génère un dataset synthétique qui imite AI4I 2020.
    Utilisé quand ai4i2020.csv n'est pas disponible.
    """
    print(f"[1/7] Génération d'un dataset synthétique ({n_samples} lignes)...")

    rng = np.random.default_rng(RANDOM_STATE)

    # Températures normales
    air_temp  = rng.normal(300, 2, n_samples)
    proc_temp = air_temp + rng.normal(10, 1, n_samples)

    # Vitesse et torque
    speed  = rng.normal(1500, 200, n_samples).clip(1000, 3000)
    torque = rng.normal(40, 10, n_samples).clip(5, 80)

    # Usure (0 → 250 minutes)
    wear = rng.uniform(0, 250, n_samples)

    # Pannes
    hdf = ((air_temp > 308) & (speed < 1380)).astype(int)
    twf = (wear > 200).astype(int) * (rng.random(n_samples) < 0.3).astype(int)
    pwf = ((torque * speed / 9550 < 3.5) | (torque * speed / 9550 > 9.0)).astype(int)
    osf = ((torque > wear * 0.005 + 13) & (wear > 150)).astype(int)
    rnf = (rng.random(n_samples) < 0.001).astype(int)
    failure = ((hdf | twf | pwf | osf | rnf) > 0).astype(int)

    df = pd.DataFrame({
        "air_temperature_k":     air_temp,
        "process_temperature_k": proc_temp,
        "rotational_speed_rpm":  speed,
        "torque_nm":             torque,
        "tool_wear_min":         wear,
        "machine_failure":       failure,
        "twf": twf, "hdf": hdf, "pwf": pwf, "osf": osf, "rnf": rnf,
    })

    print(f"  → Dataset synthétique créé : {failure.sum()} pannes ({failure.mean()*100:.1f}%)")

    # Sauvegarder pour réutilisation
    df.to_csv("ai4i2020_synthetic.csv", index=False)
    print("  → Sauvegardé dans ai4i2020_synthetic.csv")

    return df


# ══════════════════════════════════════════════════════════════
# 4. Entraînement
# ══════════════════════════════════════════════════════════════

def train_models(X, y_binary, y_degradation, y_ttf, feature_names: list) -> tuple:
    print("\n[3/7] Split train/test...")

    X_train, X_test, y_bin_train, y_bin_test, y_deg_train, y_deg_test, y_ttf_train, y_ttf_test = \
        train_test_split(
            X, y_binary, y_degradation, y_ttf,
            test_size=TEST_SIZE,
            random_state=RANDOM_STATE,
            stratify=y_binary,
        )

    print(f"  Train : {len(X_train)} | Test : {len(X_test)}")

    # ── Normalisation ─────────────────────────────────────────
    print("\n[4/7] Normalisation (StandardScaler)...")
    scaler = StandardScaler()
    X_train_s = scaler.fit_transform(X_train)
    X_test_s  = scaler.transform(X_test)

    # ── Oversampling minoritaire (SMOTE manuel) ───────────────
    print("\n[5/7] Équilibrage des classes...")
    minority_idx = np.where(y_bin_train == 1)[0]
    majority_idx = np.where(y_bin_train == 0)[0]

    if len(minority_idx) < len(majority_idx) // 5:
        # Oversampling de la classe minoritaire (×5 max)
        target_n = min(len(majority_idx), len(minority_idx) * 5)
        minority_oversampled = resample(
            minority_idx, replace=True, n_samples=target_n, random_state=RANDOM_STATE
        )
        all_idx    = np.concatenate([majority_idx, minority_oversampled])
        X_train_s  = X_train_s[all_idx]
        y_bin_train_bal = y_bin_train.values[all_idx] if hasattr(y_bin_train, "values") else y_bin_train[all_idx]
        y_deg_train_bal = y_deg_train[all_idx] if isinstance(y_deg_train, np.ndarray) else y_deg_train.values[all_idx]
        y_ttf_train_bal = y_ttf_train[all_idx] if isinstance(y_ttf_train, np.ndarray) else y_ttf_train.values[all_idx]
        print(f"  Oversampling : {len(minority_idx)} → {target_n} exemples minoritaires.")
    else:
        y_bin_train_bal = y_bin_train.values if hasattr(y_bin_train, "values") else y_bin_train
        y_deg_train_bal = y_deg_train if isinstance(y_deg_train, np.ndarray) else y_deg_train.values
        y_ttf_train_bal = y_ttf_train if isinstance(y_ttf_train, np.ndarray) else y_ttf_train.values

    # ── Classifier (panne / pas de panne) ────────────────────
    print("\n[6/7] Entraînement Random Forest Classifier...")
    clf = RandomForestClassifier(**RF_PARAMS_CLF)
    clf.fit(X_train_s, y_bin_train_bal)

    # ── Régresseur (score de dégradation) ────────────────────
    print("       Entraînement Random Forest Régresseur (dégradation)...")
    reg_deg = RandomForestRegressor(**RF_PARAMS_REG)
    reg_deg.fit(X_train_s, y_deg_train_bal)

    # ── Régresseur (temps avant panne) ───────────────────────
    print("       Entraînement Random Forest Régresseur (TTF)...")
    reg_ttf = RandomForestRegressor(**RF_PARAMS_REG)
    reg_ttf.fit(X_train_s, y_ttf_train_bal)

    return clf, reg_deg, reg_ttf, scaler, X_test_s, y_bin_test, y_deg_test, y_ttf_test, feature_names


# ══════════════════════════════════════════════════════════════
# 5. Évaluation
# ══════════════════════════════════════════════════════════════

def evaluate(clf, reg_deg, reg_ttf, scaler,
             X_test_s, y_bin_test, y_deg_test, y_ttf_test,
             feature_names: list) -> str:

    print("\n[7/7] Évaluation...")

    y_pred_bin  = clf.predict(X_test_s)
    y_proba_bin = clf.predict_proba(X_test_s)[:, 1]
    y_pred_deg  = reg_deg.predict(X_test_s)
    y_pred_ttf  = reg_ttf.predict(X_test_s)

    y_bin_arr = y_bin_test.values if hasattr(y_bin_test, "values") else y_bin_test

    report_lines = []
    report_lines.append("=" * 60)
    report_lines.append("RAPPORT D'ÉVALUATION — NetTwin Maintenance Prédictive")
    report_lines.append("=" * 60)

    # Classification
    report_lines.append("\n── Classifier (panne / pas de panne) ──")
    report_lines.append(classification_report(y_bin_arr, y_pred_bin,
                                               target_names=["OK", "PANNE"]))
    try:
        auc = roc_auc_score(y_bin_arr, y_proba_bin)
        report_lines.append(f"AUC-ROC : {auc:.4f}")
    except Exception:
        pass

    cm = confusion_matrix(y_bin_arr, y_pred_bin)
    report_lines.append(f"\nMatrice de confusion :\n{cm}")

    # Dégradation
    mae_deg = mean_absolute_error(y_deg_test, y_pred_deg)
    r2_deg  = r2_score(y_deg_test, y_pred_deg)
    report_lines.append(f"\n── Régresseur dégradation ──")
    report_lines.append(f"MAE  : {mae_deg:.4f}")
    report_lines.append(f"R²   : {r2_deg:.4f}")

    # TTF
    mae_ttf = mean_absolute_error(y_ttf_test, y_pred_ttf)
    r2_ttf  = r2_score(y_ttf_test, y_pred_ttf)
    report_lines.append(f"\n── Régresseur TTF (temps avant panne) ──")
    report_lines.append(f"MAE  : {mae_ttf:.2f} minutes")
    report_lines.append(f"R²   : {r2_ttf:.4f}")

    # Feature importance
    report_lines.append(f"\n── Importance des features ──")
    importances = clf.feature_importances_
    for fname, imp in sorted(zip(feature_names, importances), key=lambda x: -x[1]):
        bar = "█" * int(imp * 40)
        report_lines.append(f"  {fname:<30} {imp:.4f}  {bar}")

    report_lines.append("\n── Mapping NetTwin ──")
    report_lines.append("  air_temperature_k       → DHT11 temperature (ESP8266-ENV)")
    report_lines.append("  process_temperature_k   → cpu_temp (/sys/class/thermal - RPi)")
    report_lines.append("  rotational_speed_rpm    → rfid_rate × 60 (lectures/min - ESP2)")
    report_lines.append("  torque_nm               → cpu_load × 100 (RPi load)")
    report_lines.append("  tool_wear_min           → uptime_min (board uptime)")
    report_lines.append("  delta_temp              → process_temp - air_temp (dissipation)")
    report_lines.append("  power_proxy             → torque × speed / 9550 (charge effective)")
    report_lines.append("  wear_torque             → wear × torque (OSF indicator)")

    report_lines.append("\n── Interprétation des résultats ──")
    report_lines.append("  AUC-ROC > 0.85 : excellent pour maintenance prédictive industrielle")
    report_lines.append("  MAE TTF < 30 min : acceptable pour planifier une intervention")
    report_lines.append("  R² dégradation > 0.7 : score de santé fiable pour le dashboard")

    report_lines.append("\n" + "=" * 60)

    full_report = "\n".join(report_lines)
    print(full_report)

    return full_report


# ══════════════════════════════════════════════════════════════
# 6. Visualisations
# ══════════════════════════════════════════════════════════════

def plot_results(clf, reg_deg, feature_names: list):
    print("\nGénération des graphiques...")

    fig, axes = plt.subplots(1, 2, figsize=(14, 5))
    fig.suptitle("NetTwin — Maintenance Prédictive (AI4I 2020)", fontsize=14, fontweight="bold")

    # Feature importance — Classifier
    imp = clf.feature_importances_
    sorted_idx = np.argsort(imp)
    colors = ["#e74c3c" if imp[i] > 0.15 else "#3498db" for i in sorted_idx]

    axes[0].barh(
        [feature_names[i] for i in sorted_idx],
        imp[sorted_idx],
        color=colors
    )
    axes[0].set_title("Importance des Features (Classifier)")
    axes[0].set_xlabel("Importance")
    axes[0].axvline(x=0.15, color="red", linestyle="--", alpha=0.5, label="Seuil élevé")
    axes[0].legend(fontsize=8)

    # Mapping visuel AI4I → NetTwin
    mapping = {
        "air_temp\n→ DHT11":        imp[feature_names.index("air_temperature_k")] if "air_temperature_k" in feature_names else 0,
        "cpu_temp\n→ RPi thermal":  imp[feature_names.index("process_temperature_k")] if "process_temperature_k" in feature_names else 0,
        "rfid_rate\n→ RFID/min":    imp[feature_names.index("rotational_speed_rpm")] if "rotational_speed_rpm" in feature_names else 0,
        "cpu_load\n→ RPi CPU":      imp[feature_names.index("torque_nm")] if "torque_nm" in feature_names else 0,
        "uptime\n→ board age":      imp[feature_names.index("tool_wear_min")] if "tool_wear_min" in feature_names else 0,
    }
    names = list(mapping.keys())
    vals  = list(mapping.values())
    bar_colors = ["#e74c3c" if v > 0.15 else "#2ecc71" if v > 0.08 else "#95a5a6" for v in vals]

    axes[1].bar(names, vals, color=bar_colors)
    axes[1].set_title("Mapping AI4I → Capteurs NetTwin")
    axes[1].set_ylabel("Importance relative")
    axes[1].set_ylim(0, max(vals) * 1.2 if vals else 1)

    plt.tight_layout()
    plt.savefig("maintenance_analysis.png", dpi=150, bbox_inches="tight")
    print("  → Graphique sauvegardé : maintenance_analysis.png")
    plt.close()


# ══════════════════════════════════════════════════════════════
# 7. Sauvegarde
# ══════════════════════════════════════════════════════════════

def save_artifacts(clf, reg_deg, reg_ttf, scaler, feature_names: list, report: str):
    print("\nSauvegarde des artefacts...")

    model_bundle = {
        "classifier":    clf,
        "regressor":     reg_deg,
        "ttf_regressor": reg_ttf,
        "feature_names": feature_names,
        "version":       "1.0",
        "trained_on":    pd.Timestamp.now().isoformat(),
        "dataset":       "AI4I 2020 (mapped to NetTwin)",
    }

    joblib.dump(model_bundle, MODEL_OUT, compress=3)
    joblib.dump(scaler,       SCALER_OUT)

    with open(REPORT_OUT, "w", encoding="utf-8") as f:
        f.write(report)

    # Résumé JSON (pour le dashboard Flask)
    summary = {
        "model_file":        MODEL_OUT,
        "scaler_file":       SCALER_OUT,
        "feature_names":     feature_names,
        "feature_mapping": {
            "air_temperature_k":     "temperature (DHT11 ESP8266-ENV)",
            "process_temperature_k": "cpu_temp (RPi /sys/class/thermal)",
            "rotational_speed_rpm":  "rfid_rate × 60 (ESP2 RFID lectures/min)",
            "torque_nm":             "cpu_load × 100 (RPi charge CPU normalisée)",
            "tool_wear_min":         "uptime_min (board uptime en minutes)",
        },
        "thresholds": {
            "proba_warning":  0.45,
            "proba_critical": 0.70,
        },
        "failure_types": {
            "0": "none — board en bonne santé",
            "1": "HDF — Heat Dissipation Failure (surchauffe)",
            "2": "TWF — Tool Wear Failure (uptime excessif)",
            "3": "PWF — Power/Signal Failure (RFID silence)",
            "4": "OSF — Overstrain Failure (CPU + chaleur)",
            "5": "RNF — Random Failure (anomalie non classifiée)",
        },
    }

    with open("maintenance_config.json", "w") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)

    print(f"  → {MODEL_OUT}")
    print(f"  → {SCALER_OUT}")
    print(f"  → {REPORT_OUT}")
    print(f"  → maintenance_config.json")
    print(f"  → maintenance_analysis.png")


# ══════════════════════════════════════════════════════════════
# Point d'entrée
# ══════════════════════════════════════════════════════════════

def main():
    print("=" * 60)
    print("  NetTwin — Entraînement Maintenance Prédictive")
    print("  Dataset : AI4I 2020 Predictive Maintenance")
    print("=" * 60)

    # Déterminer la source de données
    use_synthetic = "--synthetic" in sys.argv or not os.path.exists(DATASET_PATH)

    if use_synthetic:
        if "--synthetic" not in sys.argv:
            print(f"\n  AVERTISSEMENT : '{DATASET_PATH}' non trouvé.")
            print("  Utilisation du dataset synthétique à la place.")
            print("  Pour de meilleures performances, téléchargez le vrai dataset :")
            print("  https://www.kaggle.com/datasets/stephanmatzka/predictive-maintenance-dataset-ai4i-2020\n")
        df = generate_synthetic_dataset(n_samples=10000)
    else:
        df = load_dataset(DATASET_PATH)

    # Pipeline complet
    X, y_binary, y_type, y_degradation, y_ttf, feature_names = prepare_features(df)

    clf, reg_deg, reg_ttf, scaler, X_test_s, y_bin_test, y_deg_test, y_ttf_test, feature_names = \
        train_models(X, y_binary, y_degradation, y_ttf, feature_names)

    report = evaluate(clf, reg_deg, reg_ttf, scaler,
                      X_test_s, y_bin_test, y_deg_test, y_ttf_test,
                      feature_names)

    try:
        plot_results(clf, reg_deg, feature_names)
    except Exception as e:
        print(f"  Graphique non généré : {e}")

    save_artifacts(clf, reg_deg, reg_ttf, scaler, feature_names, report)

    print("\n✓ Entraînement terminé avec succès.")
    print("  Vous pouvez maintenant utiliser predictive_maintenance.py")
    print("  Le modèle sera chargé automatiquement au démarrage.\n")


if __name__ == "__main__":
    main()
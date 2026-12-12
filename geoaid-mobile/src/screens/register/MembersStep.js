import { mergeResidentStyles } from "../../residentPolish";
import { useState } from "react";
import {
  View,
  Text,
  TextInput,
  TouchableOpacity,
  ScrollView,
  StyleSheet,
  Image,
} from "react-native";
import * as ImagePicker from "expo-image-picker";
import SelectField from "../../components/SelectField";
import { PlusIcon, ArrowRightIcon } from "../../components/icons";

const RELATIONS = [
  "Head",
  "Spouse",
  "Child",
  "Parent",
  "Sibling",
  "Grandchild",
  "Other",
];

let nextId = 1;
const makeMember = (overrides = {}) => ({
  id: nextId++,
  fullName: "",
  age: "",
  relation: "Other",
  idPhoto: null, // { uri, fileName, mimeType } -- photo of a valid ID
  ...overrides,
});

function MembersStep({ headName, initialValue, onContinue, onBack }) {
  const [members, setMembers] = useState(() => {
    if (initialValue?.length) return initialValue;
    return [makeMember({ fullName: headName || "", relation: "Head" })];
  });
  const [error, setError] = useState("");

  const updateMember = (id, field, value) => {
    setMembers((prev) =>
      prev.map((m) => (m.id === id ? { ...m, [field]: value } : m)),
    );
  };

  const addMember = () => {
    setMembers((prev) => [...prev, makeMember()]);
  };

  const removeMember = (id) => {
    setMembers((prev) => prev.filter((m) => m.id !== id));
  };

  // Photo of this member's valid ID (government ID, school ID, etc.).
  const setIdPhoto = (id, asset) => {
    updateMember(id, "idPhoto", {
      uri: asset.uri,
      fileName: asset.fileName || "id.jpg",
      mimeType: asset.mimeType || "image/jpeg",
    });
  };

  const takeIdPhoto = async (id) => {
    setError("");
    const perm = await ImagePicker.requestCameraPermissionsAsync();
    if (!perm.granted) {
      setError("Allow camera access to take a photo of the ID.");
      return;
    }
    const result = await ImagePicker.launchCameraAsync({ quality: 0.7 });
    if (!result.canceled && result.assets?.length)
      setIdPhoto(id, result.assets[0]);
  };

  const chooseIdPhoto = async (id) => {
    setError("");
    const perm = await ImagePicker.requestMediaLibraryPermissionsAsync();
    if (!perm.granted) {
      setError("Allow photo access to upload the ID.");
      return;
    }
    const result = await ImagePicker.launchImageLibraryAsync({ quality: 0.7 });
    if (!result.canceled && result.assets?.length)
      setIdPhoto(id, result.assets[0]);
  };

  const handleSubmit = () => {
    setError("");

    if (members.length === 0) {
      setError("Add at least the head of household.");
      return;
    }

    for (const m of members) {
      if (!m.fullName.trim()) {
        setError("Every member needs a full name.");
        return;
      }
      const ageNum = Number(m.age);
      if (m.age === "" || Number.isNaN(ageNum) || ageNum < 0 || ageNum > 120) {
        setError(`Enter a valid age for ${m.fullName.trim()}.`);
        return;
      }
      if (m.relation === "Head" && !m.idPhoto) {
        setError(`Add a photo of a valid ID for ${m.fullName.trim()}.`);
        return;
      }
    }

    if (!members.some((m) => m.relation === "Head")) {
      setError("One member must be marked as Head of Household.");
      return;
    }

    onContinue(
      members.map((m) => ({
        ...m,
        fullName: m.fullName.trim(),
        age: Number(m.age),
      })),
    );
  };

  return (
    <ScrollView
      contentContainerStyle={styles.form}
      keyboardShouldPersistTaps="handled"
      keyboardDismissMode="on-drag"
    >
      {error ? (
        <View style={styles.errorBox}>
          <Text style={styles.errorText}>{error}</Text>
        </View>
      ) : null}

      <Text style={styles.intro}>
        Add everyone in your household. This list is used for evacuation
        check-in, so include every family member who lives with you.
      </Text>

      <View style={styles.list}>
        {members.map((m, index) => (
          <View style={styles.card} key={m.id}>
            <View style={styles.cardHeader}>
              <Text style={styles.cardNumber}>Member {index + 1}</Text>
              {members.length > 1 && (
                <TouchableOpacity
                  onPress={() => removeMember(m.id)}
                  accessibilityLabel={`Remove member ${index + 1}`}
                >
                  <Text style={styles.removeBtn}>Remove</Text>
                </TouchableOpacity>
              )}
            </View>

            <Text style={styles.label}>Full Name</Text>
            <TextInput
              style={styles.input}
              placeholder="Juan Dela Cruz"
              placeholderTextColor="#64748B"
              selectionColor="#2563EB"
              autoCapitalize="words"
              value={m.fullName}
              onChangeText={(v) => updateMember(m.id, "fullName", v)}
            />

            <View style={styles.row}>
              <View style={[styles.rowField, styles.ageField]}>
                <Text style={styles.label}>Age</Text>
                <TextInput
                  style={styles.input}
                  keyboardType="number-pad"
                  placeholderTextColor="#64748B"
                  selectionColor="#2563EB"
                  placeholder="0"
                  value={String(m.age)}
                  onChangeText={(v) => updateMember(m.id, "age", v)}
                />
              </View>
              <View style={[styles.rowField, styles.relationField]}>
                <Text style={styles.label}>Relation</Text>
                <SelectField
                  value={m.relation}
                  onChange={(v) => updateMember(m.id, "relation", v)}
                  options={RELATIONS}
                  placeholder="Select relationship"
                />
              </View>
            </View>

            <Text style={styles.label}>
              Photo of Valid ID{m.relation === "Head" ? "" : " (optional)"}
            </Text>
            {m.idPhoto ? (
              <View style={styles.idPreviewWrap}>
                <Image
                  source={{ uri: m.idPhoto.uri }}
                  style={styles.idPreview}
                  resizeMode="cover"
                />
              </View>
            ) : null}
            <View style={styles.idButtons}>
              <TouchableOpacity
                style={styles.idBtn}
                onPress={() => takeIdPhoto(m.id)}
              >
                <Text style={styles.idBtnText}>
                  {m.idPhoto ? "Retake" : "Take Photo"}
                </Text>
              </TouchableOpacity>
              <TouchableOpacity
                style={styles.idBtn}
                onPress={() => chooseIdPhoto(m.id)}
              >
                <Text style={styles.idBtnText}>Gallery</Text>
              </TouchableOpacity>
            </View>
          </View>
        ))}
      </View>

      <TouchableOpacity style={styles.addBtn} onPress={addMember}>
        <PlusIcon />
        <Text style={styles.addBtnText}>Add Another Member</Text>
      </TouchableOpacity>

      <View style={styles.actions}>
        <TouchableOpacity style={styles.backLinkBtn} onPress={onBack}>
          <Text style={styles.backLinkText}>Back</Text>
        </TouchableOpacity>
        <TouchableOpacity style={styles.continueBtn} onPress={handleSubmit}>
          <Text style={styles.continueBtnText}>
            Next: Vulnerability Assessment
          </Text>
          <ArrowRightIcon />
        </TouchableOpacity>
      </View>
    </ScrollView>
  );
}

const themedStyles = mergeResidentStyles(
  {
    form: { paddingBottom: 32 },
    errorBox: {
      backgroundColor: "#fdecec",
      borderWidth: 1,
      borderColor: "#f5b5b5",
      borderRadius: 8,
      padding: 10,
      marginBottom: 12,
    },
    errorText: { color: "#b42318", fontSize: 13 },
    intro: { fontSize: 13, color: "#4b5563", lineHeight: 18, marginBottom: 14 },
    list: { gap: 14 },
    card: {
      backgroundColor: "#fff",
      borderRadius: 12,
      borderWidth: 1,
      borderColor: "#eef0f3",
      padding: 14,
    },
    cardHeader: {
      flexDirection: "row",
      justifyContent: "space-between",
      alignItems: "center",
      marginBottom: 6,
    },
    cardNumber: { fontSize: 13, fontWeight: "700", color: "#0f172a" },
    removeBtn: { fontSize: 12, color: "#dc2626", fontWeight: "600" },
    label: {
      fontSize: 13,
      fontWeight: "600",
      color: "#374151",
      marginBottom: 6,
      marginTop: 10,
    },
    input: {
      borderWidth: 1,
      borderColor: "#d1d5db",
      borderRadius: 10,
      paddingHorizontal: 12,
      paddingVertical: 10,
      fontSize: 15,
    },
    row: { flexDirection: "row", gap: 12 },
    rowField: { flex: 1 },
    pickerWrap: {
      borderWidth: 1,
      borderColor: "#d1d5db",
      borderRadius: 10,
      overflow: "hidden",
    },
    addBtn: {
      flexDirection: "row",
      gap: 8,
      borderWidth: 1,
      borderColor: "#2563eb",
      borderRadius: 10,
      paddingVertical: 12,
      alignItems: "center",
      justifyContent: "center",
      marginTop: 16,
    },
    addBtnText: { color: "#2563eb", fontWeight: "600", fontSize: 14 },
    actions: {
      flexDirection: "row",
      gap: 12,
      marginTop: 20,
      alignItems: "center",
    },
    backLinkBtn: { paddingVertical: 14, paddingHorizontal: 8 },
    backLinkText: { color: "#374151", fontWeight: "600", fontSize: 14 },
    continueBtn: {
      flex: 1,
      flexDirection: "row",
      gap: 8,
      backgroundColor: "#2563eb",
      borderRadius: 10,
      paddingVertical: 14,
      alignItems: "center",
      justifyContent: "center",
    },
    continueBtnText: { color: "#fff", fontWeight: "700", fontSize: 14 },
    idPreviewWrap: {
      borderRadius: 12,
      overflow: "hidden",
      borderWidth: 1,
      borderColor: "#CBD5E1",
      marginBottom: 10,
    },
    idPreview: { width: "100%", height: 150, backgroundColor: "#E2E8F0" },
    idButtons: { flexDirection: "row", gap: 10 },
    idBtn: {
      flex: 1,
      borderWidth: 1,
      borderColor: "#2563EB",
      backgroundColor: "#EFF6FF",
      borderRadius: 12,
      minHeight: 46,
      alignItems: "center",
      justifyContent: "center",
      paddingHorizontal: 8,
    },
    idBtnText: {
      color: "#1D4ED8",
      fontWeight: "600",
      fontSize: 14,
      textAlign: "center",
    },
  },
  "members",
);

// Always apply explicit high-contrast styles last, including when residentPolish
// injects screen-wide variants or the device is using a dark system theme.
const styles = StyleSheet.create({
  ...themedStyles,
  form: { ...themedStyles.form, paddingTop: 6, paddingBottom: 36 },
  intro: {
    ...themedStyles.intro,
    color: "#475569",
    fontSize: 14,
    lineHeight: 21,
  },
  card: {
    ...themedStyles.card,
    backgroundColor: "#FFFFFF",
    borderColor: "#E2E8F0",
    borderRadius: 14,
  },
  cardNumber: { ...themedStyles.cardNumber, color: "#0F172A", fontSize: 15 },
  label: {
    ...themedStyles.label,
    color: "#1E293B",
    fontSize: 14,
    marginBottom: 8,
  },
  input: {
    ...themedStyles.input,
    color: "#0F172A",
    backgroundColor: "#FFFFFF",
    borderColor: "#CBD5E1",
    borderWidth: 1,
    borderRadius: 12,
    fontSize: 16,
    minHeight: 48,
    paddingHorizontal: 12,
  },
  ageField: { flex: 0.65, minWidth: 0 },
  relationField: { flex: 1.35, minWidth: 0 },
  addBtn: {
    ...themedStyles.addBtn,
    backgroundColor: "#EFF6FF",
    borderColor: "#2563EB",
    borderRadius: 12,
    minHeight: 48,
  },
  addBtnText: { ...themedStyles.addBtnText, color: "#1D4ED8", fontSize: 14 },
  backLinkText: { ...themedStyles.backLinkText, color: "#334155" },
  continueBtn: {
    ...themedStyles.continueBtn,
    backgroundColor: "#2563EB",
    borderRadius: 12,
    minHeight: 52,
    paddingHorizontal: 8,
  },
  continueBtnText: {
    ...themedStyles.continueBtnText,
    color: "#FFFFFF",
    fontSize: 13,
    flexShrink: 1,
    textAlign: "center",
  },
  errorText: { ...themedStyles.errorText, color: "#B42318" },
});

export default MembersStep;

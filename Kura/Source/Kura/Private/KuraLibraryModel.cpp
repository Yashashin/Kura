#include "KuraLibraryModel.h"

#include "DesktopPlatformModule.h"
#include "Dom/JsonObject.h"
#include "Framework/Application/SlateApplication.h"
#include "GenericPlatform/GenericPlatformFile.h"
#include "HAL/FileManager.h"
#include "HAL/PlatformMisc.h"
#include "HAL/PlatformProcess.h"
#include "IDesktopPlatform.h"
#include "Misc/FileHelper.h"
#include "Misc/Paths.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"

#if PLATFORM_WINDOWS
#include "Windows/AllowWindowsPlatformTypes.h"
#include <windows.h>
#include "Windows/HideWindowsPlatformTypes.h"
#else
#include <stdio.h>
#endif

DEFINE_LOG_CATEGORY_STATIC(LogKura, Log, All);

namespace
{
	const TCHAR* GDefaultLibPrefix = TEXT("/Game/_AssetLib");

	TSharedPtr<FJsonObject> LoadConfig()
	{
		const FString AppData = FPlatformMisc::GetEnvironmentVariable(TEXT("APPDATA"));
		if (AppData.IsEmpty())
		{
			return nullptr;
		}
		FString Json;
		if (!FFileHelper::LoadFileToString(Json, *(AppData / TEXT("Kura") / TEXT("config.json"))))
		{
			return nullptr;
		}
		TSharedPtr<FJsonObject> Obj;
		const TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(Json);
		FJsonSerializer::Deserialize(Reader, Obj);
		return Obj;
	}

	void ReadStringArray(const TSharedPtr<FJsonObject>& Obj, const TCHAR* Field, TArray<FString>& Out)
	{
		const TArray<TSharedPtr<FJsonValue>>* Arr = nullptr;
		if (Obj->TryGetArrayField(Field, Arr))
		{
			for (const TSharedPtr<FJsonValue>& V : *Arr)
			{
				Out.Add(V->AsString());
			}
		}
	}

	/** Replace Path with Text in one step (FIX-023 C review 1): a unique temp
	 *  file in the same folder, then a rename that replaces the old file
	 *  atomically - MoveFileExW(REPLACE_EXISTING) on Windows, rename(2)
	 *  elsewhere. IFileManager::Move(bReplace) deletes the destination
	 *  first (FileManagerGeneric.cpp, 5.7 / 5.8), which is not atomic. The
	 *  parent folder is created first (first run). */
	bool WriteFileAtomically(const FString& Path, const FString& Text)
	{
		const FString Dir = FPaths::GetPath(Path);
		IFileManager::Get().MakeDirectory(*Dir, /*Tree*/ true);
		const FString Temp = FPaths::CreateTempFilename(*Dir, TEXT("config."), TEXT(".kura-staging"));
		if (!FFileHelper::SaveStringToFile(Text, *Temp,
			FFileHelper::EEncodingOptions::ForceUTF8WithoutBOM))
		{
			IFileManager::Get().Delete(*Temp, false, false, true);
			return false;
		}
		const FString TempFull = FPaths::ConvertRelativePathToFull(Temp);
		const FString PathFull = FPaths::ConvertRelativePathToFull(Path);
	#if PLATFORM_WINDOWS
		const bool bMoved = ::MoveFileExW(*TempFull, *PathFull,
			MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH) != 0;
	#else
		const bool bMoved = ::rename(TCHAR_TO_UTF8(*TempFull), TCHAR_TO_UTF8(*PathFull)) == 0;
	#endif
		if (!bMoved)
		{
			IFileManager::Get().Delete(*Temp, false, false, true);
		}
		return bMoved;
	}

	/** Mirror of kura/store.py meta_shape_error + the file/package identity
	 *  check of store.iter_metas (FIX-023 review 20): the panel lists exactly
	 *  the entries the index holds. */
	bool IsUsableMeta(const TSharedPtr<FJsonObject>& M, const FString& Prefix,
		const FString& MetaDir, const FString& File)
	{
		static const TCHAR* Required[] = { TEXT("package"), TEXT("class"), TEXT("sha256"),
			TEXT("engine_version"), TEXT("ingested_at"), TEXT("updated_at") };
		for (const TCHAR* Key : Required)
		{
			FString Value;
			if (!M->TryGetStringField(Key, Value) || Value.IsEmpty()
				|| M->Values.FindRef(Key)->Type != EJson::String)
			{
				return false;
			}
		}
		const FString Package = M->GetStringField(TEXT("package"));
		if (!Package.StartsWith(Prefix, ESearchCase::CaseSensitive))
		{
			return false;
		}
		// The package must be this file's own path, exactly (review 09).
		FString Rel = File;
		if (!FPaths::MakePathRelativeTo(Rel, *(MetaDir + TEXT("/"))))
		{
			return false;
		}
		Rel.ReplaceInline(TEXT("\\"), TEXT("/"));
		if (!Rel.EndsWith(TEXT(".json"))
			|| Package.Mid(Prefix.Len()) != Rel.LeftChop(5))
		{
			return false;
		}
		const TSharedPtr<FJsonValue> Size = M->Values.FindRef(TEXT("size"));
		if (!Size.IsValid() || Size->Type != EJson::Number
			|| Size->AsNumber() < 0 || FMath::Frac(Size->AsNumber()) != 0.0)
		{
			return false;
		}
		for (const TCHAR* Key : { TEXT("source_project"), TEXT("notes") })
		{
			const TSharedPtr<FJsonValue> V = M->Values.FindRef(Key);
			if (V.IsValid() && V->Type != EJson::String)
			{
				return false;
			}
		}
		for (const TCHAR* Key : { TEXT("tags"), TEXT("hard_deps"), TEXT("engine_deps"),
			TEXT("collections"), TEXT("required_plugins") })
		{
			const TSharedPtr<FJsonValue> V = M->Values.FindRef(Key);
			if (!V.IsValid())
			{
				continue;
			}
			if (V->Type != EJson::Array)
			{
				return false;
			}
			for (const TSharedPtr<FJsonValue>& Item : V->AsArray())
			{
				if (!Item.IsValid() || Item->Type != EJson::String)
				{
					return false;
				}
			}
		}
		const TSharedPtr<FJsonValue> Root = M->Values.FindRef(TEXT("is_root"));
		return !Root.IsValid() || Root->Type == EJson::Boolean || Root->Type == EJson::Number;
	}

	/** A meta json with the stat the walk already had to read anyway. */
	struct FMetaFile
	{
		FString Path;
		FDateTime Stamp;
		int64 Size = 0;
	};

	class FMetaWalker : public IPlatformFile::FDirectoryStatVisitor
	{
	public:
		TArray<FMetaFile> Files;

		virtual bool Visit(const TCHAR* Path, const FFileStatData& Stat) override
		{
			if (!Stat.bIsDirectory)
			{
				FString File(Path);
				if (File.EndsWith(TEXT(".json"), ESearchCase::IgnoreCase))
				{
					Files.Add({ MoveTemp(File), Stat.ModificationTime, Stat.FileSize });
				}
			}
			return true;
		}
	};

	/** ClassTabs' "|"-separated class lists, split once. Doing it per call made
	 *  the tab test five heap allocations per entry per filter pass, which at
	 *  library scale is 50k allocations for one keystroke (2026-08-20). */
	const TArray<TArray<FString>>& TabClassNames()
	{
		static const TArray<TArray<FString>> Cached = []()
		{
			TArray<TArray<FString>> Result;
			for (int32 Idx = 0; Idx < KuraLibrary::NumClassTabs; ++Idx)
			{
				TArray<FString> Names;
				FString(KuraLibrary::ClassTabs[Idx].Classes).ParseIntoArray(Names, TEXT("|"));
				Result.Add(MoveTemp(Names));
			}
			return Result;
		}();
		return Cached;
	}

	/** Name order at every level, matching what the directory walk this
	 *  replaced produced. */
	void SortFolderLevel(TArray<TSharedPtr<FKuraFolderNode>>& Nodes)
	{
		Nodes.Sort([](const TSharedPtr<FKuraFolderNode>& A, const TSharedPtr<FKuraFolderNode>& B)
		{
			return A->Name < B->Name;
		});
		for (const TSharedPtr<FKuraFolderNode>& Node : Nodes)
		{
			SortFolderLevel(Node->Children);
		}
	}
}

FString KuraLibrary::GetDefaultLibraryRoot()
{
	// Fresh-install default: <user>\Documents\Kura Library. Must match
	// kura/config.py default_library_root().
	FString Home = FPlatformMisc::GetEnvironmentVariable(TEXT("USERPROFILE"));
	if (Home.IsEmpty())
	{
		Home = FPlatformProcess::UserHomeDir();
	}
	return FPaths::Combine(Home, TEXT("Documents"), TEXT("Kura Library"));
}

bool KuraLibrary::IsConfigured()
{
	// Absence of config.json = the user has never saved settings = first run
	// (SPEC F5, 2026-07-14). Keep in sync with kura/config.config_file_exists.
	const FString Path = GetConfigFilePath();
	return !Path.IsEmpty() && FPaths::FileExists(Path);
}

FString KuraLibrary::GetLibraryRoot()
{
	FString Root = GetDefaultLibraryRoot();
	if (const TSharedPtr<FJsonObject> Cfg = LoadConfig())
	{
		Cfg->TryGetStringField(TEXT("library_root"), Root);
	}
	const FString EnvRoot = FPlatformMisc::GetEnvironmentVariable(TEXT("KURA_LIBRARY_ROOT"));
	if (!EnvRoot.IsEmpty())
	{
		Root = EnvRoot;
	}
	return Root;
}

FString KuraLibrary::GetLibPrefix()
{
	FString Prefix = GDefaultLibPrefix;
	if (const TSharedPtr<FJsonObject> Cfg = LoadConfig())
	{
		Cfg->TryGetStringField(TEXT("lib_prefix"), Prefix);
	}
	return Prefix;
}

FString KuraLibrary::GetMaterialPreviewMesh()
{
	// Empty = UE's default material thumbnail (the sphere); matches config.py.
	FString Mesh;
	if (const TSharedPtr<FJsonObject> Cfg = LoadConfig())
	{
		Cfg->TryGetStringField(TEXT("material_preview_mesh"), Mesh);
	}
	return Mesh;
}

double KuraLibrary::GetConfigNumber(const TCHAR* Key, double Default)
{
	double Value = Default;
	if (const TSharedPtr<FJsonObject> Cfg = LoadConfig())
	{
		Cfg->TryGetNumberField(Key, Value);
	}
	return Value;
}

FString KuraLibrary::GetConfigString(const TCHAR* Key)
{
	FString Value;
	if (const TSharedPtr<FJsonObject> Cfg = LoadConfig())
	{
		Cfg->TryGetStringField(Key, Value);
	}
	return Value;
}

bool KuraLibrary::SaveConfig(const TMap<FString, FString>& StringFields,
	const TMap<FString, double>& NumberFields)
{
	const FString AppData = FPlatformMisc::GetEnvironmentVariable(TEXT("APPDATA"));
	if (AppData.IsEmpty())
	{
		return false;
	}
	// Strict on writes (FIX-023 review 23): a config.json that exists but
	// cannot be read or parsed is never replaced by one built from scratch -
	// that would silently drop the library root and every unknown key. Only
	// a missing file (first run) starts empty.
	const FString Path = AppData / TEXT("Kura") / TEXT("config.json");
	TSharedPtr<FJsonObject> Cfg;
	if (IFileManager::Get().FileExists(*Path))
	{
		Cfg = LoadConfig(); // keep unknown keys intact
		if (!Cfg.IsValid())
		{
			UE_LOG(LogKura, Error, TEXT("Kura settings could not be read, not overwritten: %s"), *Path);
			return false;
		}
	}
	else
	{
		Cfg = MakeShared<FJsonObject>();
	}
	for (const TPair<FString, FString>& Pair : StringFields)
	{
		Cfg->SetStringField(Pair.Key, Pair.Value);
	}
	for (const TPair<FString, double>& Pair : NumberFields)
	{
		Cfg->SetNumberField(Pair.Key, Pair.Value);
	}
	FString Out;
	const TSharedRef<TJsonWriter<>> Writer = TJsonWriterFactory<>::Create(&Out);
	if (!FJsonSerializer::Serialize(Cfg.ToSharedRef(), Writer))
	{
		return false;
	}
	return WriteFileAtomically(Path, Out);
}

bool KuraLibrary::ReadConfigText(FString& OutText, bool& bOutExists)
{
	const FString Path = GetConfigFilePath();
	bOutExists = !Path.IsEmpty() && IFileManager::Get().FileExists(*Path);
	OutText.Reset();
	return !bOutExists || FFileHelper::LoadFileToString(OutText, *Path);
}

bool KuraLibrary::RestoreConfigText(const FString& Text, bool bExisted)
{
	const FString Path = GetConfigFilePath();
	if (Path.IsEmpty())
	{
		return false;
	}
	if (!bExisted)
	{
		return IFileManager::Get().Delete(*Path, false, false, true);
	}
	return WriteFileAtomically(Path, Text);
}

bool KuraLibrary::ValidateLibraryRoot(const FString& Root, FString& OutError)
{
	// One rule for both settings flows (first-run dialog and Settings).
	if (Root.IsEmpty() || FPaths::IsRelative(Root))
	{
		OutError = TEXT("The library folder must be an absolute path (e.g. D:\\Kura Library).");
		return false;
	}
	return true;
}

FString KuraLibrary::GetConfigFilePath()
{
	const FString AppData = FPlatformMisc::GetEnvironmentVariable(TEXT("APPDATA"));
	return AppData.IsEmpty() ? FString() : AppData / TEXT("Kura") / TEXT("config.json");
}

bool KuraLibrary::PickDirectory(const FString& Title, const FString& InitialDir, FString& OutDir)
{
	IDesktopPlatform* Desktop = FDesktopPlatformModule::Get();
	if (!Desktop)
	{
		return false;
	}
	const void* ParentHandle =
		FSlateApplication::Get().FindBestParentWindowHandleForDialogs(nullptr);
	FString Seed = InitialDir;
	if (Seed.IsEmpty() || !FPaths::DirectoryExists(Seed))
	{
		// Fall back to the parent of the intended root so the dialog opens
		// somewhere sensible even before the folder exists.
		Seed = FPaths::GetPath(InitialDir);
	}
	return Desktop->OpenDirectoryDialog(ParentHandle, Title, Seed, OutDir);
}

FString KuraLibrary::GetTreeDir()
{
	// "/Game/_AssetLib" -> "<root>/Content/_AssetLib" (SPEC 5.1)
	FString Rel = GetLibPrefix();
	Rel.RemoveFromStart(TEXT("/Game/"));
	return GetLibraryRoot() / TEXT("Content") / Rel;
}

TArray<TSharedPtr<FKuraEntry>> KuraLibrary::LoadEntries(
	const TArray<TSharedPtr<FKuraEntry>>* Previous, int32* OutUnreadable,
	const FString& RootOverride, const FString& PrefixOverride)
{
	if (OutUnreadable)
	{
		*OutUnreadable = 0;
	}
	TArray<TSharedPtr<FKuraEntry>> Out;
	const FString MetaDir = (RootOverride.IsEmpty() ? GetLibraryRoot() : RootOverride) / TEXT("Meta");
	const FString Prefix = (PrefixOverride.IsEmpty() ? GetLibPrefix() : PrefixOverride) + TEXT("/");

	// One stat-carrying walk instead of a name walk plus an open per file: the
	// timestamps are what decide whether a file has to be parsed at all.
	FMetaWalker Walker;
	IFileManager::Get().IterateDirectoryStatRecursively(*MetaDir, Walker);
	TArray<FMetaFile>& Files = Walker.Files;
	Files.Sort([](const FMetaFile& A, const FMetaFile& B) { return A.Path < B.Path; });

	TMap<FString, TSharedPtr<FKuraEntry>> Reusable;
	if (Previous)
	{
		Reusable.Reserve(Previous->Num());
		for (const TSharedPtr<FKuraEntry>& E : *Previous)
		{
			if (!E->MetaFile.IsEmpty())
			{
				Reusable.Add(E->MetaFile, E);
			}
		}
	}

	TMap<FString, TSharedPtr<FKuraEntry>> ByPackage;
	for (const FMetaFile& Meta : Files)
	{
		const FString& File = Meta.Path;
		// Meta/ also hosts collections.json at its top, which describes the
		// classification tree rather than an asset. Matched at the top level
		// only: an asset named "collections" further down owns a meta file
		// with exactly that name, and skipping it by name anywhere would drop
		// that entry from the panel without a word (2026-08-23; keep in sync
		// with config.RESERVED_META_FILES and store.iter_metas).
		if (FPaths::GetCleanFilename(File).Equals(TEXT("collections.json"), ESearchCase::IgnoreCase)
			&& FPaths::IsSamePath(FPaths::GetPath(File), MetaDir))
		{
			continue;
		}
		if (const TSharedPtr<FKuraEntry>* Kept = Reusable.Find(File))
		{
			if ((*Kept)->MetaStamp == Meta.Stamp && (*Kept)->MetaSize == Meta.Size)
			{
				// Reverse edges are rebuilt over the whole set below, so the
				// carried-over entry has to arrive without last pass's.
				(*Kept)->Referrers.Reset();
				ByPackage.Add((*Kept)->Package, *Kept);
				Out.Add(*Kept);
				continue;
			}
		}
		FString Json;
		TSharedPtr<FJsonObject> M;
		// A file that cannot be opened, and one that parses but is not a usable
		// entry by the same rule as store.meta_shape_error (FIX-023 review 20),
		// count as damaged too - otherwise the panel and the index disagree.
		bool bParsed = FFileHelper::LoadFileToString(Json, *File);
		if (bParsed)
		{
			const TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(Json);
			bParsed = FJsonSerializer::Deserialize(Reader, M) && M.IsValid()
				&& IsUsableMeta(M, Prefix, MetaDir, File);
		}
		if (!bParsed)
		{
			// Truncated by a crash or a full disk. The asset is still in the
			// library but cannot be shown; counted so the panel can say so
			// instead of letting it vanish without a word (D1, 2026-11-17).
			UE_LOG(LogKura, Warning, TEXT("Failed to parse meta %s"), *File);
			if (OutUnreadable)
			{
				++*OutUnreadable;
			}
			continue;
		}

		const TSharedPtr<FKuraEntry> E = MakeShared<FKuraEntry>();
		M->TryGetStringField(TEXT("package"), E->Package);
		if (!E->Package.StartsWith(Prefix))
		{
			UE_LOG(LogKura, Warning, TEXT("Meta with foreign package skipped: %s"), *File);
			continue;
		}
		E->RelPath = E->Package.Mid(Prefix.Len());
		E->ThumbPath = MetaDir / E->RelPath + TEXT(".png");
		int32 SlashIdx = INDEX_NONE;
		if (E->RelPath.FindLastChar(TEXT('/'), SlashIdx))
		{
			E->Folder = E->RelPath.Left(SlashIdx);
			E->Name = E->RelPath.Mid(SlashIdx + 1);
		}
		else
		{
			E->Name = E->RelPath;
		}

		M->TryGetStringField(TEXT("class"), E->Class);
		M->TryGetStringField(TEXT("sha256"), E->Sha256);
		double Size = 0.0;
		M->TryGetNumberField(TEXT("size"), Size);
		E->Size = static_cast<int64>(Size);
		M->TryGetStringField(TEXT("engine_version"), E->EngineVersion);
		M->TryGetStringField(TEXT("ingested_at"), E->IngestedAt);
		M->TryGetStringField(TEXT("updated_at"), E->UpdatedAt);
		M->TryGetStringField(TEXT("source_project"), E->SourceProject);
		M->TryGetStringField(TEXT("notes"), E->Notes);
		M->TryGetBoolField(TEXT("is_root"), E->bIsRoot);
		ReadStringArray(M, TEXT("tags"), E->Tags);
		ReadStringArray(M, TEXT("collections"), E->Collections);
		ReadStringArray(M, TEXT("hard_deps"), E->HardDeps);
		ReadStringArray(M, TEXT("engine_deps"), E->EngineDeps);

		E->MetaFile = File;
		E->MetaStamp = Meta.Stamp;
		E->MetaSize = Meta.Size;
		E->PackageLower = E->Package.ToLower();
		E->NotesLower = E->Notes.ToLower();
		E->TagsLower.Reserve(E->Tags.Num());
		for (const FString& T : E->Tags)
		{
			E->TagsLower.Add(T.ToLower());
		}

		ByPackage.Add(E->Package, E);
		Out.Add(E);
	}

	// Reverse dependency edges (SPEC 5.3): detail panel + delete guard hints.
	for (const TSharedPtr<FKuraEntry>& E : Out)
	{
		for (const FString& Dep : E->HardDeps)
		{
			if (const TSharedPtr<FKuraEntry>* Target = ByPackage.Find(Dep))
			{
				(*Target)->Referrers.Add(E->Package);
			}
		}
	}
	for (const TSharedPtr<FKuraEntry>& E : Out)
	{
		E->Referrers.Sort();
	}
	return Out;
}

bool KuraLibrary::ClassMatchesTab(const FString& ClassName, int32 Tab)
{
	if (Tab < 0 || Tab >= NumClassTabs)
	{
		return true;
	}
	const TArray<FString>& Names = TabClassNames()[Tab];
	if (Names.Num() == 0)
	{
		return true; // the All tab
	}
	return Names.Contains(ClassName);
}

int32 KuraLibrary::AllTabIndex()
{
	for (int32 Idx = 0; Idx < NumClassTabs; ++Idx)
	{
		if (TabClassNames()[Idx].Num() == 0)
		{
			return Idx;
		}
	}
	return 0;
}

bool KuraLibrary::IsAllTab(int32 Tab)
{
	return Tab >= 0 && Tab < NumClassTabs && TabClassNames()[Tab].Num() == 0;
}

int32 KuraLibrary::TabIndexForClass(const FString& ClassName)
{
	for (int32 Idx = 0; Idx < NumClassTabs; ++Idx)
	{
		if (IsAllTab(Idx))
		{
			continue; // the All tab is the fallback, not a match
		}
		if (ClassMatchesTab(ClassName, Idx))
		{
			return Idx;
		}
	}
	return AllTabIndex();
}

int32 FKuraCollectionNode::CountForTab(int32 Tab) const
{
	if (KuraLibrary::IsAllTab(Tab))
	{
		return Count;
	}
	int32 Total = 0;
	for (const TPair<FString, int32>& Pair : ClassCounts)
	{
		if (KuraLibrary::ClassMatchesTab(Pair.Key, Tab))
		{
			Total += Pair.Value;
		}
	}
	return Total;
}

TArray<TSharedPtr<FKuraFolderNode>> KuraLibrary::LoadFolderTree(
	const TArray<TSharedPtr<FKuraEntry>>& Entries)
{
	// One tree for the whole asset tree since 2026-08-10 (Q24): the folder
	// layout no longer encodes type, so there is nothing to split it by.
	//
	// Built from the entries rather than from a directory walk (2026-08-23).
	// The tree is exactly "folders that hold entries, plus their ancestors",
	// and every entry already carries its own folder - so the walk was a
	// second full pass over the library on top of the meta walk, re-deriving
	// what was in memory already (2,717 directory enumerations per refresh at
	// reference scale; 0.05 s warm, 2.4 s cold). It also drops phantom nodes:
	// a directory left behind on disk with nothing registered in it used to
	// show up in the tree as an empty folder.
	TArray<TSharedPtr<FKuraFolderNode>> Roots;
	TMap<FString, TSharedPtr<FKuraFolderNode>> ByPath;
	TArray<FString> Segments;
	for (const TSharedPtr<FKuraEntry>& E : Entries)
	{
		if (E->Folder.IsEmpty())
		{
			continue; // an entry at the top of the tree adds no folder
		}
		Segments.Reset();
		E->Folder.ParseIntoArray(Segments, TEXT("/"));
		FString Path;
		TArray<TSharedPtr<FKuraFolderNode>>* Siblings = &Roots;
		for (const FString& Segment : Segments)
		{
			Path = Path.IsEmpty() ? Segment : Path + TEXT("/") + Segment;
			// The node lives on the heap, so the pointer into its Children
			// survives whatever the map does to itself on the next insert.
			TSharedPtr<FKuraFolderNode>& Node = ByPath.FindOrAdd(Path);
			if (!Node.IsValid())
			{
				Node = MakeShared<FKuraFolderNode>();
				Node->Name = Segment;
				Node->RelPath = Path;
				Siblings->Add(Node);
			}
			Siblings = &Node->Children;
		}
	}
	SortFolderLevel(Roots);
	return Roots;
}

TArray<TSharedPtr<FKuraCollectionNode>> KuraLibrary::LoadCollectionTree(
	const TArray<TSharedPtr<FKuraEntry>>& Entries)
{
	TArray<TSharedPtr<FKuraCollectionNode>> Roots;

	FString Json;
	const FString Path = GetLibraryRoot() / TEXT("Meta") / TEXT("collections.json");
	TSharedPtr<FJsonObject> Doc;
	if (FFileHelper::LoadFileToString(Json, *Path))
	{
		const TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(Json);
		if (!FJsonSerializer::Deserialize(Reader, Doc))
		{
			UE_LOG(LogKura, Warning, TEXT("Failed to parse %s"), *Path);
			Doc.Reset();
		}
	}

	// Direct membership counts; rolled up into ancestors after the tree is
	// built. Kept split by class as well so each tab can show its own number
	// and hide the collections it has nothing to say about (F2/F8).
	//
	// Members, not numbers: an entry filed in both a collection and one of
	// its children is ONE entry of the parent, so the roll-up has to be a set
	// union. Adding child counts up counted it twice, and disagreed with
	// kura.catalog.list_tree() (2026-11-17).
	TMap<FString, TArray<const FKuraEntry*>> DirectMembers;
	TMap<FString, int32> UnsortedClassCounts;
	TMap<FString, int32> SharedClassCounts;
	int32 UnsortedCount = 0;
	int32 SharedCount = 0;
	for (const TSharedPtr<FKuraEntry>& E : Entries)
	{
		// Roots only (SPEC F8): an entry whose root flag was unset keeps its
		// membership ids, but the grid never lists it under the collection, so
		// counting it made a collection read 1 and show nothing - the same
		// rule as kura.library's root-member queries (review 13, 2026-11-21).
		if (E->bIsRoot)
		{
			for (const FString& Cid : E->Collections)
			{
				DirectMembers.FindOrAdd(Cid).Add(E.Get());
			}
		}
		if (E->bIsRoot && E->Collections.Num() == 0)
		{
			++UnsortedCount;
			UnsortedClassCounts.FindOrAdd(E->Class)++;
		}
		if (E->Referrers.Num() >= SharedReferrerThreshold)
		{
			++SharedCount;
			SharedClassCounts.FindOrAdd(E->Class)++;
		}
	}

	// Flat id -> node, then parent wiring. A node whose parent is missing
	// (hand-edited file, interrupted delete) surfaces at the top rather than
	// disappearing - same rule as kura.catalog.
	TMap<FString, TSharedPtr<FKuraCollectionNode>> ById;
	TArray<TPair<FString, FString>> Parents; // id -> parent id
	TArray<TPair<FString, int32>> Order;     // id -> sort order
	const TArray<TSharedPtr<FJsonValue>>* Items = nullptr;
	if (Doc.IsValid() && Doc->TryGetArrayField(TEXT("collections"), Items))
	{
		for (const TSharedPtr<FJsonValue>& V : *Items)
		{
			const TSharedPtr<FJsonObject>* Obj = nullptr;
			if (!V->TryGetObject(Obj))
			{
				continue;
			}
			FString Id, Name, Parent;
			(*Obj)->TryGetStringField(TEXT("id"), Id);
			(*Obj)->TryGetStringField(TEXT("name"), Name);
			(*Obj)->TryGetStringField(TEXT("parent"), Parent);
			if (Id.IsEmpty() || Name.IsEmpty() || ById.Contains(Id))
			{
				continue;
			}
			double SortOrder = 0.0;
			(*Obj)->TryGetNumberField(TEXT("order"), SortOrder);
			const TSharedPtr<FKuraCollectionNode> Node = MakeShared<FKuraCollectionNode>();
			Node->Id = Id;
			Node->Name = Name;
			ById.Add(Id, Node);
			Parents.Emplace(Id, Parent);
			Order.Emplace(Id, (int32)SortOrder);
		}
	}
	for (const TPair<FString, FString>& Pair : Parents)
	{
		const TSharedPtr<FKuraCollectionNode> Node = ById[Pair.Key];
		if (const TSharedPtr<FKuraCollectionNode>* Parent = ById.Find(Pair.Value))
		{
			(*Parent)->Children.Add(Node);
		}
		else
		{
			Roots.Add(Node);
		}
	}

	TMap<FString, int32> OrderById;
	for (const TPair<FString, int32>& Pair : Order)
	{
		OrderById.Add(Pair.Key, Pair.Value);
	}
	// Sorts a level and fills each node's counts from the union of its own
	// members and everything filed below it; OutMembers receives that union
	// for the level as a whole, which is what the parent needs.
	TFunction<void(TArray<TSharedPtr<FKuraCollectionNode>>&, TSet<const FKuraEntry*>&)> SortAndRollUp =
		[&SortAndRollUp, &OrderById, &DirectMembers](
			TArray<TSharedPtr<FKuraCollectionNode>>& Nodes, TSet<const FKuraEntry*>& OutMembers)
	{
		Nodes.Sort([&OrderById](const TSharedPtr<FKuraCollectionNode>& A,
			const TSharedPtr<FKuraCollectionNode>& B)
		{
			const int32 OA = OrderById.FindRef(A->Id);
			const int32 OB = OrderById.FindRef(B->Id);
			return OA != OB ? OA < OB : A->Name.Compare(B->Name, ESearchCase::IgnoreCase) < 0;
		});
		for (const TSharedPtr<FKuraCollectionNode>& Node : Nodes)
		{
			// Show what clicking the node will actually list, which includes
			// what is filed in its children (kura.catalog.members).
			TSet<const FKuraEntry*> Members;
			SortAndRollUp(Node->Children, Members);
			if (const TArray<const FKuraEntry*>* Direct = DirectMembers.Find(Node->Id))
			{
				Members.Append(*Direct);
			}
			Node->Count = Members.Num();
			Node->ClassCounts.Reset();
			for (const FKuraEntry* Member : Members)
			{
				Node->ClassCounts.FindOrAdd(Member->Class)++;
			}
			OutMembers.Append(Members);
		}
	};
	TSet<const FKuraEntry*> AllFiled;
	SortAndRollUp(Roots, AllFiled);

	if (UnsortedCount > 0)
	{
		// Last, and only while it has something in it: an always-present empty
		// bucket would just be noise in a fully filed library.
		const TSharedPtr<FKuraCollectionNode> Unsorted = MakeShared<FKuraCollectionNode>();
		Unsorted->Id = UnsortedId;
		Unsorted->Name = TEXT("Unsorted");
		Unsorted->Count = UnsortedCount;
		Unsorted->ClassCounts = UnsortedClassCounts;
		Unsorted->bUnsorted = true;
		Roots.Add(Unsorted);
	}

	if (SharedCount > 0)
	{
		// The one browsing entrance to shared infrastructure (masters, material
		// functions, parameter collections, placeholder textures). They are
		// non-root and, being shared, are excluded from every collection's
		// "owned dependencies" by definition - so without this node they exist
		// in the library and appear nowhere in this view (SPEC 5.4).
		const TSharedPtr<FKuraCollectionNode> Shared = MakeShared<FKuraCollectionNode>();
		Shared->Id = SharedId;
		Shared->Name = TEXT("Shared Dependencies");
		Shared->Count = SharedCount;
		Shared->ClassCounts = SharedClassCounts;
		Shared->bShared = true;
		Roots.Add(Shared);
	}
	return Roots;
}
